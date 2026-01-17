"""
Unit tests for v1.0.1 follow-up review feature.

Tests the logic without making actual CLI calls.
"""
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import json

from duo.diff_tools import (
    DiffResult, ReviewResult, ReviewFinding, FollowupInfo, RejectedFile,
    get_file_diffs, codex_review_diff,
)


class TestRequestedFilesParsing:
    """Test that requested_files are parsed and validated correctly."""

    @pytest.mark.asyncio
    async def test_parses_valid_requested_files(self):
        """Codex requests files from omitted_files list → accepted."""
        mock_codex = AsyncMock()
        mock_codex.send.return_value = MagicMock(content='''```json
{
    "approved": true,
    "summary": "Code looks good but need to see omitted files",
    "plan_match": true,
    "plan_deviations": [],
    "findings": [],
    "requested_files": ["module_5.py", "module_6.py"]
}
```''')

        diff = DiffResult(
            diff_text="diff content here",
            files_changed=["module_1.py", "module_5.py", "module_6.py"],
            insertions=100,
            deletions=10,
            truncated=True,
            base_ref="abc123",
            scope="all",
            included_files=["module_1.py"],
            omitted_files=["module_5.py", "module_6.py"],
            oversize_files=[],
        )

        review = await codex_review_diff(
            mock_codex, diff,
            task_summary="Test task",
            agreed_plan="Test plan",
        )

        assert review.requested_files == ["module_5.py", "module_6.py"]
        assert review._rejected_requests == []

    @pytest.mark.asyncio
    async def test_rejects_files_not_in_omitted(self):
        """Codex requests file not in omitted_files → rejected with reason."""
        mock_codex = AsyncMock()
        mock_codex.send.return_value = MagicMock(content='''```json
{
    "approved": true,
    "summary": "Need to see more files",
    "plan_match": true,
    "plan_deviations": [],
    "findings": [],
    "requested_files": ["module_5.py", "not_in_list.py", "module_6.py"]
}
```''')

        diff = DiffResult(
            diff_text="diff content",
            files_changed=["module_1.py", "module_5.py", "module_6.py"],
            insertions=100,
            deletions=10,
            truncated=True,
            base_ref="abc123",
            scope="all",
            included_files=["module_1.py"],
            omitted_files=["module_5.py", "module_6.py"],
            oversize_files=[],
        )

        review = await codex_review_diff(
            mock_codex, diff,
            task_summary="Test task",
            agreed_plan="Test plan",
        )

        # Valid files accepted
        assert review.requested_files == ["module_5.py", "module_6.py"]
        # Invalid file rejected with reason
        assert len(review._rejected_requests) == 1
        assert review._rejected_requests[0].file == "not_in_list.py"
        assert review._rejected_requests[0].reason == "not_in_omitted"

    @pytest.mark.asyncio
    async def test_limits_to_3_files(self):
        """Codex requests more than 3 files → only first 3 processed."""
        mock_codex = AsyncMock()
        mock_codex.send.return_value = MagicMock(content='''```json
{
    "approved": true,
    "summary": "Need many files",
    "plan_match": true,
    "plan_deviations": [],
    "findings": [],
    "requested_files": ["m1.py", "m2.py", "m3.py", "m4.py", "m5.py"]
}
```''')

        diff = DiffResult(
            diff_text="diff",
            files_changed=["m1.py", "m2.py", "m3.py", "m4.py", "m5.py"],
            insertions=50,
            deletions=5,
            truncated=True,
            base_ref="abc123",
            scope="all",
            included_files=[],
            omitted_files=["m1.py", "m2.py", "m3.py", "m4.py", "m5.py"],
            oversize_files=[],
        )

        review = await codex_review_diff(
            mock_codex, diff,
            task_summary="Test",
            agreed_plan="Plan",
        )

        # Only first 3 processed
        assert len(review.requested_files) == 3
        assert review.requested_files == ["m1.py", "m2.py", "m3.py"]


class TestFollowupInfo:
    """Test FollowupInfo serialization."""

    def test_to_dict_with_rejected_files(self):
        """FollowupInfo.to_dict() includes rejected_files when present."""
        info = FollowupInfo(
            attempted=True,
            provided_files=["module_5.py"],
            missing_files=["module_6.py"],
            rejected_files=[
                RejectedFile(file="bad.py", reason="not_in_omitted"),
                RejectedFile(file="123", reason="not_string"),
            ],
            reason="codex_request",
        )

        result = info.to_dict()

        assert result["attempted"] is True
        assert result["provided_files"] == ["module_5.py"]
        assert result["missing_files"] == ["module_6.py"]
        assert result["reason"] == "codex_request"
        assert result["rejected_files"] == [
            {"file": "bad.py", "reason": "not_in_omitted"},
            {"file": "123", "reason": "not_string"},
        ]

    def test_to_dict_without_rejected_files(self):
        """FollowupInfo.to_dict() omits rejected_files when empty."""
        info = FollowupInfo(
            attempted=True,
            provided_files=["module_5.py"],
            missing_files=[],
            rejected_files=[],
            reason="codex_request",
        )

        result = info.to_dict()

        assert "rejected_files" not in result


class TestMergeReviews:
    """Test the review merge logic."""

    def test_dedup_includes_severity_category(self):
        """Deduplication key includes severity/category to preserve upgrades."""
        from duo.debate_orchestrator import DebateOrchestrator

        # Create minimal orchestrator for testing
        with patch.object(DebateOrchestrator, '__init__', lambda x: None):
            orch = DebateOrchestrator()

        initial = ReviewResult(
            approved=True,
            summary="Initial review",
            findings=[
                ReviewFinding(
                    severity="note",
                    category="style",
                    file="test.py",
                    line=10,
                    message="Consider renaming variable",
                ),
            ],
            plan_match=True,
        )

        # Same file/line/message but upgraded severity
        followup = ReviewResult(
            approved=False,
            summary="Follow-up found issues",
            findings=[
                ReviewFinding(
                    severity="warning",  # Upgraded from note
                    category="style",
                    file="test.py",
                    line=10,
                    message="Consider renaming variable",
                ),
            ],
            plan_match=True,
        )

        followup_info = FollowupInfo(attempted=True, reason="test")

        merged = orch._merge_reviews(initial, followup, followup_info)

        # Both findings preserved (different severity)
        assert len(merged.findings) == 2
        severities = {f.severity for f in merged.findings}
        assert severities == {"note", "warning"}

    def test_conservative_approval(self):
        """Merged approval is conservative (both must approve)."""
        from duo.debate_orchestrator import DebateOrchestrator

        with patch.object(DebateOrchestrator, '__init__', lambda x: None):
            orch = DebateOrchestrator()

        initial = ReviewResult(approved=True, summary="OK", plan_match=True)
        followup = ReviewResult(approved=False, summary="Issues", plan_match=True)
        info = FollowupInfo(attempted=True, reason="test")

        merged = orch._merge_reviews(initial, followup, info)

        assert merged.approved is False  # Conservative

    def test_conservative_plan_match(self):
        """Merged plan_match is conservative (both must match)."""
        from duo.debate_orchestrator import DebateOrchestrator

        with patch.object(DebateOrchestrator, '__init__', lambda x: None):
            orch = DebateOrchestrator()

        initial = ReviewResult(approved=True, summary="OK", plan_match=True)
        followup = ReviewResult(approved=True, summary="OK", plan_match=False)
        info = FollowupInfo(attempted=True, reason="test")

        merged = orch._merge_reviews(initial, followup, info)

        assert merged.plan_match is False  # Conservative


class TestReviewResultSerialization:
    """Test ReviewResult.to_dict() includes all follow-up info."""

    def test_includes_followup_in_dict(self):
        """ReviewResult.to_dict() includes full followup info."""
        review = ReviewResult(
            approved=True,
            summary="All good",
            findings=[],
            plan_match=True,
            followup=FollowupInfo(
                attempted=True,
                provided_files=["a.py", "b.py"],
                missing_files=["c.py"],
                rejected_files=[RejectedFile(file="d.py", reason="not_in_omitted")],
                reason="codex_request",
            ),
        )

        result = review.to_dict()

        assert "followup" in result
        assert result["followup"]["attempted"] is True
        assert result["followup"]["provided_files"] == ["a.py", "b.py"]
        assert result["followup"]["rejected_files"] == [
            {"file": "d.py", "reason": "not_in_omitted"}
        ]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
