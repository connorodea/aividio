# Capture release actions in order without contacting a remote or creating a Git tag.
built=0
moved=0
tagged=0

git() {
  case "$*" in
    "remote get-url origin") echo https://github.com/connorodea/aividio.git ;;
    "branch --show-current") echo main ;;
    "status --porcelain"|"fetch origin main --tags") ;;
    "rev-parse HEAD")
      if (( moved )); then echo bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb; else echo "$SHA0"; fi ;;
    "rev-parse origin/main") echo "$SHA0" ;;
    "rev-parse --verify "*) (( tagged )) ;;
    "rev-parse "*"^{commit}") echo "$SHA0" ;;
    "tag -a "*) tagged=1; echo "tag $*" >&2 ;;
    "push "*) echo sent >&2; if [[ "$MOVE_AT" == push ]]; then moved=1; fi ;;
    *) return 99 ;;
  esac
}

uv() {
  case "$*" in
    *"python -c "*) return 1 ;;
    build*)
      : > "$3/aividio-0.7.0.whl"
      built=1
      echo built >&2
      if [[ "$MOVE_AT" == build ]]; then moved=1; fi ;;
    *"release_manifest.py create "*)
      if (( built )); then echo "create $*" >&2; fi
      echo '{}' ;;
    *"release_manifest.py verify "*) if [[ "$MOVE_AT" == verify ]]; then moved=1; fi ;;
    *) return 98 ;;
  esac
}

gh() {
  case "$1" in
    auth) echo 'account connorodea, Active account: true' ;;
    api) echo '[]' ;;
    release) echo draft >&2 ;;
    *) return 97 ;;
  esac
}
