# Bash fixtures for the local deploy-script tests. Each function runs in its own command scope.
docker() (
  app=$VS_DEPLOY_APP_DIR
  tag=${VS_IMAGE_TAG:-}
  printf 'trace> %s %s\n' "$tag" "$*" >&2
  case "$1 $2" in
    "image inspect")
      image=${!#}
      if [[ "$image" == *:0.7.0 && -f "$app/missing-prior-image" ]]; then exit 1; fi
      if [[ "$image" == *:0.7.0 && -f "$app/replace-prior-images" ]]; then image+=-replaced; fi
      echo "sha256:$image"; exit 0 ;;
    "inspect "*)
      if [[ "$*" == *".Image"* ]]; then
        container=${!#}
        service=${container#video-studio-}
        service=${service%-1}
        state=true
        [[ "$service" != "${STOPPED_SERVICE:-}" ]] || state=false
        id="sha256:video-studio-$service:$(<"$app/CURRENT_TAG")"
        [[ "$service" != "${STALE_SERVICE:-}" ]] || id=other-image
        echo "$state $id"
      else
        echo 'true 0'
      fi
      exit 0 ;;
  esac
  case " $* " in
    *" psql "*) printf '%s\n' "$(<"$app/database-schema")" ;;
    *" config --services ")
      if [[ -n "${DELAY_CONFIG:-}" ]]; then /bin/sleep "$DELAY_CONFIG"; fi
      [[ -z "${FAIL_COMPOSE:-}" ]] || exit 1
      printf 'api\nworker\nweb\n' ;;
    *" run --rm migrate ")
      if [[ -n "${NEW_SCHEMA:-}" ]]; then echo "$NEW_SCHEMA" > "$app/database-schema"; fi ;;
    *" up "*" api "*)
      printf %s "$tag" > "$app/running-tag"
      if [[ "$tag" == 0.8.0 ]]; then
        if [[ -n "${REPLACE_PREVIOUS_ON_START:-}" ]]; then : > "$app/replace-prior-images"; fi
        if [[ -n "${REMOVE_PREVIOUS_ON_START:-}" ]]; then : > "$app/missing-prior-image"; fi
        if [[ -n "${CLEAR_IDS_ON_START:-}" ]]; then : > "$app/images.0.7.0.ids"; fi
        case "${CHANGE_PREVIOUS_COMPOSE_ON_START:-}" in
          missing-compose) mv "$app/compose.prod.0.7.0.yaml" "$app/preserved-compose.0.7.0.yaml" ;;
          ?*) printf 'services: {}\n# changed during activation\n' > "$app/compose.prod.0.7.0.yaml" ;;
        esac
      fi ;;
  esac
)

curl() (
  if [[ -n "${REQUIRE_CURL_TIMEOUT:-}" && " $* " != *" --max-time "* ]]; then exit 99; fi
  [[ -s "$VS_DEPLOY_APP_DIR/running-tag" ]] || exit 22
  [[ "$(<"$VS_DEPLOY_APP_DIR/running-tag")" != "${FAIL_VERSION:-}" ]] || exit 22
  if [[ " $* " == *' %{http_code} '* ]]; then printf 307; fi
)

flock() { :; }
sleep() { :; }
