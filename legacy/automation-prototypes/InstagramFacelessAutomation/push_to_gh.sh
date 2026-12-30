set -euo pipefail

  REMOTE_URL="git@github.com:connorodea/InstagramFacelessAutomation.git"

  if git remote get-url origin >/dev/null 2>&1; then
    git remote set-url origin "$REMOTE_URL"
  else
    git remote add origin "$REMOTE_URL"
  fi

  current_branch="$(git symbolic-ref --short HEAD)"
  if [[ "$current_branch" != "main" ]]; then
    git branch -M main
  fi

  git push -u origin main

