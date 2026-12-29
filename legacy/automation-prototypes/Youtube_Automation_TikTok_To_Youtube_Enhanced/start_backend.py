#!/usr/bin/env python3
"""
YouTube Automation Backend Starter
Run this script to start the FastAPI backend server
"""

import subprocess
import sys
import os

def install_backend_dependencies():
    """Install backend dependencies"""
    print("Installing backend dependencies...")
    try:
        subprocess.check_call([
            sys.executable, "-m", "pip", "install", "-r", "backend/requirements.txt"
        ])
        print("✅ Backend dependencies installed successfully")
    except subprocess.CalledProcessError as e:
        print(f"❌ Failed to install backend dependencies: {e}")
        sys.exit(1)

def start_backend():
    """Start the FastAPI backend server"""
    print("Starting FastAPI backend server...")
    try:
        os.chdir("backend")
        subprocess.run([sys.executable, "-m", "uvicorn", "main:app", "--reload", "--host", "0.0.0.0", "--port", "8000"])
    except KeyboardInterrupt:
        print("\n🛑 Backend server stopped")
    except Exception as e:
        print(f"❌ Failed to start backend server: {e}")
        sys.exit(1)

if __name__ == "__main__":
    print("🚀 YouTube Automation Backend")
    print("=" * 40)
    
    # Check if backend directory exists
    if not os.path.exists("backend"):
        print("❌ Backend directory not found")
        sys.exit(1)
    
    # Install dependencies
    install_backend_dependencies()
    
    # Start the server
    start_backend()