#!/bin/bash
# Duo v2 - Debate-Driven Multi-Agent Orchestrator
# Installation Script

set -e

echo "
    ____              
   / __ \__  ______  
  / / / / / / / __ \ 
 / /_/ / /_/ / /_/ / 
/_____/\__,_/\____/  

Installing Duo v2 - Debate-Driven Development
"

# Check Python version
python_version=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
required_version="3.10"

if [ "$(printf '%s\n' "$required_version" "$python_version" | sort -V | head -n1)" != "$required_version" ]; then
    echo "Error: Python 3.10+ required (found $python_version)"
    exit 1
fi

echo "Python version: $python_version"

# Check for Claude CLI
if command -v claude &> /dev/null; then
    echo "Claude CLI: found"
else
    echo "Claude CLI: NOT FOUND"
    echo "  Install with: npm install -g @anthropic-ai/claude-code"
    echo "  Then run: claude (to sign in)"
fi

# Check for Codex CLI
if command -v codex &> /dev/null; then
    echo "Codex CLI: found"
else
    echo "Codex CLI: NOT FOUND"
    echo "  Install with: npm install -g @openai/codex"
    echo "  Then run: codex (to sign in with ChatGPT account)"
    echo "  Requires: ChatGPT Pro subscription (\$200/mo) for unlimited GPT-5.2 Pro"
fi

# Check for ripgrep (optional but recommended)
if command -v rg &> /dev/null; then
    echo "ripgrep: found (faster searches)"
else
    echo "ripgrep: not found (will use grep, consider installing for speed)"
    echo "  Install with: apt install ripgrep  OR  brew install ripgrep"
fi

# Check for tree (optional)
if command -v tree &> /dev/null; then
    echo "tree: found"
else
    echo "tree: not found (will use find for directory listing)"
fi

echo ""
echo "Installing Python package..."

# Install in development mode
pip install -e . --quiet

echo ""
echo "Creating config directory..."
mkdir -p ~/.duo/logs
mkdir -p ~/.duo/escalations

# Create default config if it doesn't exist
if [ ! -f ~/.duo/config.json ]; then
    cat > ~/.duo/config.json << 'EOF'
{
    "max_debate_rounds": 5,
    "max_impl_iterations": 5,
    "debate_style": "adversarial",
    "require_tests": true,
    "auto_commit": true,
    "escalation_triggers": [
        "security",
        "breaking_change",
        "architecture_decision",
        "unclear_requirements"
    ]
}
EOF
    echo "Created default config at ~/.duo/config.json"
fi

echo ""
echo "Installation complete!"
echo ""
echo "Before using Duo, make sure both CLIs are authenticated:"
echo "  claude   # Sign in with your Claude account"
echo "  codex    # Sign in with your ChatGPT Pro account"
echo ""
echo "Quick start:"
echo "  cd your-project"
echo "  duo add \"Your task description\" -d \"Detailed description\""
echo "  duo start"
echo ""
echo "Workflow: Claude plans -> GPT challenges -> Debate -> Consensus -> Implement -> Review"
echo ""
echo "For help:"
echo "  duo --help"
echo ""
