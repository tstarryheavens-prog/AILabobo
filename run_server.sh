#!/bin/bash
export PATH="/opt/homebrew/bin:/Library/Frameworks/Python.framework/Versions/3.12/bin:$PATH"
cd /home/miner/apps/SmartAILife/ai_company/dashboard
exec /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 server.py
