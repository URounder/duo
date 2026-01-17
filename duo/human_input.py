"""
Human Input Handler - Manages escalations and human feedback
"""
import asyncio
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional
import uuid


class EscalationType(Enum):
    CLARIFICATION_NEEDED = "clarification_needed"
    REVIEW_CONCERN = "review_concern"
    ARCHITECTURE_DECISION = "architecture_decision"
    SECURITY_CONCERN = "security_concern"
    MAX_ITERATIONS = "max_iterations"
    COST_LIMIT = "cost_limit"
    ERROR = "error"


@dataclass
class EscalationRequest:
    id: str
    session_id: str
    escalation_type: EscalationType
    message: str
    context: str
    created_at: datetime = field(default_factory=datetime.now)
    responded: bool = False
    response: Optional[str] = None
    action: Optional[str] = None  # "continue", "abort", "modify"


@dataclass
class HumanResponse:
    session_id: str
    message: str
    action: str  # "continue", "abort", "modify"


class HumanInputHandler:
    """
    Handles escalations to humans via multiple channels:
    - File-based (for CLI watching)
    - Terminal notification
    - Future: Slack, Discord, email
    """
    
    def __init__(self, storage_path: Optional[Path] = None):
        self.storage_path = storage_path or Path.home() / ".duo" / "escalations"
        self.storage_path.mkdir(parents=True, exist_ok=True)
        
        self.pending_requests: dict[str, EscalationRequest] = {}
        self._load_pending()
    
    async def request_input(
        self,
        session_id: str,
        escalation_type: EscalationType,
        message: str,
        context: str
    ) -> str:
        """Create an escalation request and notify human"""
        request = EscalationRequest(
            id=str(uuid.uuid4())[:8],
            session_id=session_id,
            escalation_type=escalation_type,
            message=message,
            context=context
        )
        
        self.pending_requests[request.id] = request
        self._save_request(request)
        
        # Notify via available channels
        await self._notify(request)
        
        return request.id
    
    async def get_responses(self) -> list[HumanResponse]:
        """Check for human responses to pending escalations"""
        responses = []
        
        for request_id, request in list(self.pending_requests.items()):
            response_file = self.storage_path / f"{request_id}.response.json"
            
            if response_file.exists():
                with open(response_file) as f:
                    data = json.load(f)
                
                response = HumanResponse(
                    session_id=request.session_id,
                    message=data.get("message", ""),
                    action=data.get("action", "continue")
                )
                responses.append(response)
                
                # Mark as responded
                request.responded = True
                request.response = data.get("message")
                request.action = data.get("action")
                
                # Archive the request
                self._archive_request(request)
                del self.pending_requests[request_id]
                
                # Clean up files
                response_file.unlink()
        
        return responses
    
    def respond_to(self, request_id: str, message: str, action: str = "continue"):
        """Programmatically respond to an escalation (for CLI use)"""
        response_file = self.storage_path / f"{request_id}.response.json"
        
        data = {
            "message": message,
            "action": action,
            "responded_at": datetime.now().isoformat()
        }
        
        with open(response_file, "w") as f:
            json.dump(data, f, indent=2)
    
    def list_pending(self) -> list[EscalationRequest]:
        """List all pending escalations"""
        return list(self.pending_requests.values())
    
    async def _notify(self, request: EscalationRequest):
        """Send notifications through available channels"""
        # Terminal notification (bell + message)
        self._terminal_notify(request)
        
        # Desktop notification if available
        self._desktop_notify(request)
        
        # Print to stdout for CLI monitoring
        self._print_escalation(request)
    
    def _terminal_notify(self, request: EscalationRequest):
        """Ring terminal bell"""
        print("\a")  # Bell character
    
    def _desktop_notify(self, request: EscalationRequest):
        """Send desktop notification"""
        title = f"Duo: {request.escalation_type.value}"
        body = request.message[:100]
        
        try:
            # Linux
            os.system(f'notify-send "{title}" "{body}" 2>/dev/null')
        except Exception:
            pass
        
        try:
            # macOS
            os.system(f'''osascript -e 'display notification "{body}" with title "{title}"' 2>/dev/null''')
        except Exception:
            pass
    
    def _print_escalation(self, request: EscalationRequest):
        """Print escalation to terminal"""
        border = "=" * 60
        print(f"\n{border}")
        print(f"HUMAN INPUT NEEDED")
        print(border)
        print(f"Session: {request.session_id}")
        print(f"Type: {request.escalation_type.value}")
        print(f"Request ID: {request.id}")
        print(border)
        print(f"\n{request.message}\n")
        print(border)
        print(f"Context:\n{request.context[:500]}...")
        print(border)
        print(f"\nTo respond, run:")
        print(f"  duo respond {request.id} --message 'your response' --action continue")
        print(f"  duo respond {request.id} --action abort")
        print(border + "\n")
    
    def _save_request(self, request: EscalationRequest):
        """Save request to file"""
        request_file = self.storage_path / f"{request.id}.request.json"
        
        data = {
            "id": request.id,
            "session_id": request.session_id,
            "escalation_type": request.escalation_type.value,
            "message": request.message,
            "context": request.context,
            "created_at": request.created_at.isoformat()
        }
        
        with open(request_file, "w") as f:
            json.dump(data, f, indent=2)
    
    def _archive_request(self, request: EscalationRequest):
        """Move completed request to archive"""
        archive_dir = self.storage_path / "archive"
        archive_dir.mkdir(exist_ok=True)
        
        request_file = self.storage_path / f"{request.id}.request.json"
        if request_file.exists():
            archive_file = archive_dir / f"{request.id}.json"
            
            data = {
                "id": request.id,
                "session_id": request.session_id,
                "escalation_type": request.escalation_type.value,
                "message": request.message,
                "context": request.context,
                "created_at": request.created_at.isoformat(),
                "responded": request.responded,
                "response": request.response,
                "action": request.action
            }
            
            with open(archive_file, "w") as f:
                json.dump(data, f, indent=2)
            
            request_file.unlink()
    
    def _load_pending(self):
        """Load pending requests from disk"""
        for request_file in self.storage_path.glob("*.request.json"):
            with open(request_file) as f:
                data = json.load(f)
            
            request = EscalationRequest(
                id=data["id"],
                session_id=data["session_id"],
                escalation_type=EscalationType(data["escalation_type"]),
                message=data["message"],
                context=data["context"],
                created_at=datetime.fromisoformat(data["created_at"])
            )
            self.pending_requests[request.id] = request
