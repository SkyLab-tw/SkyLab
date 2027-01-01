#!/usr/bin/env bash
# Minimal post-deployment smoke test. It discovers every model visible to the
# restricted Campus credential and sends one small request to each: a chat
# completion for chat models and an embeddings request for embedding models.
# Embedding models are recognised from a mode/supported_endpoints field in the
# model list, or from AI_API_SMOKE_EMBEDDING_MODELS (comma/space-separated
# model ids), because some model lists return only an id. It never calls
# LiteLLM administration endpoints.
set -euo pipefail

: "${AI_API_SMOKE_KEY:?set an isolated, approved ccai_* smoke credential}"

base_url="${AI_API_PUBLIC_BASE_URL:-http://127.0.0.1:8000/api/v1}"
timeout="${AI_API_SMOKE_TIMEOUT:-120}"
python_bin="${AI_API_SMOKE_PYTHON:-python3}"
base_url="${base_url%/}"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

embedding_models=()
if [[ -n "${AI_API_SMOKE_EMBEDDING_MODELS:-}" ]]; then
  read -ra embedding_models <<<"${AI_API_SMOKE_EMBEDDING_MODELS//,/ }"
fi

is_embedding_model() {
  local candidate="$1"
  local listed
  for listed in "${embedding_models[@]}"; do
    if [[ "$listed" == "$candidate" ]]; then
      return 0
    fi
  done
  return 1
}

if ! command -v "$python_bin" >/dev/null 2>&1; then
  printf 'Python interpreter not found: %s\n' "$python_bin" >&2
  exit 1
fi

curl_api() {
  # Keep the user credential out of curl's command arguments and output.
  curl --silent --show-error --fail-with-body \
    --connect-timeout 10 \
    --max-time "$timeout" \
    --config <(printf 'header = "Authorization: Bearer %s"\n' "$AI_API_SMOKE_KEY") \
    "$@"
}

printf 'Checking public model list...\n'
curl_api "$base_url/ai-proxy/models" >"$workdir/models.json"
models=()
model_kinds=()
while IFS=$'\t' read -r model_id model_kind; do
  if [[ -n "$model_id" ]]; then
    models+=("$model_id")
    model_kinds+=("${model_kind:-chat}")
  fi
done < <(
  "$python_bin" - "$workdir/models.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    payload = json.load(source)

seen: set[str] = set()
for item in payload.get("data", []):
    if not isinstance(item, dict):
        continue
    model_id = item.get("id")
    if not isinstance(model_id, str) or not model_id or model_id in seen:
        continue
    seen.add(model_id)
    info = item.get("model_info") if isinstance(item.get("model_info"), dict) else {}
    mode = item.get("mode") or info.get("mode")
    endpoints = item.get("supported_endpoints") or info.get("supported_endpoints")
    kind = "chat"
    if isinstance(mode, str) and mode.lower() == "embedding":
        kind = "embedding"
    elif (
        isinstance(endpoints, list)
        and endpoints
        and all(isinstance(endpoint, str) for endpoint in endpoints)
        and "/v1/embeddings" in endpoints
        and "/v1/chat/completions" not in endpoints
    ):
        kind = "embedding"
    print(f"{model_id}\t{kind}")
PY
)
if (( ${#models[@]} == 0 )); then
  printf 'No public AI models were returned.\n' >&2
  exit 1
fi

total="${#models[@]}"
failed_models=()

check_model() {
  local model="$1"
  local result_file="$2"
  local payload

  if ! payload="$(
    "$python_bin" - "$model" <<'PY'
import json
import sys

print(json.dumps({
    "model": sys.argv[1],
    "messages": [{"role": "user", "content": "Reply with OK."}],
    "max_tokens": 8,
    "stream": False,
}))
PY
  )"; then
    printf 'Unable to build the smoke request for model: %s\n' "$model" >&2
    return 1
  fi

  if ! curl_api -H 'Content-Type: application/json' \
    --data "$payload" \
    "$base_url/ai-proxy/chat/completions" >"$result_file"; then
    printf 'Chat completion request failed for model: %s\n' "$model" >&2
    return 1
  fi

  if ! "$python_bin" - "$result_file" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    payload = json.load(source)

choices = payload.get("choices")
usage = payload.get("usage")
if not isinstance(choices, list) or not choices:
    raise SystemExit("chat response choices are missing")
if not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
    raise SystemExit("chat response message is missing")
if not isinstance(usage, dict):
    raise SystemExit("chat response usage is missing")
PY
  then
    printf 'Chat completion response validation failed for model: %s\n' "$model" >&2
    return 1
  fi
}

check_embedding_model() {
  local model="$1"
  local result_file="$2"
  local payload

  if ! payload="$(
    "$python_bin" - "$model" <<'PY'
import json
import sys

print(json.dumps({
    "model": sys.argv[1],
    "input": "OK",
}))
PY
  )"; then
    printf 'Unable to build the smoke request for model: %s\n' "$model" >&2
    return 1
  fi

  if ! curl_api -H 'Content-Type: application/json' \
    --data "$payload" \
    "$base_url/ai-proxy/embeddings" >"$result_file"; then
    printf 'Embeddings request failed for model: %s\n' "$model" >&2
    return 1
  fi

  if ! "$python_bin" - "$result_file" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    payload = json.load(source)

data = payload.get("data")
if not isinstance(data, list) or not data:
    raise SystemExit("embedding response data is missing")
if not isinstance(data[0], dict):
    raise SystemExit("embedding response data entry is missing")
embedding = data[0].get("embedding")
if (
    not isinstance(embedding, list)
    or not embedding
    or not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in embedding)
):
    raise SystemExit("embedding response vector is missing")
PY
  then
    printf 'Embeddings response validation failed for model: %s\n' "$model" >&2
    return 1
  fi
}

for index in "${!models[@]}"; do
  model="${models[$index]}"
  result_file="$workdir/model-$index.json"
  if [[ "${model_kinds[$index]:-chat}" == "embedding" ]] || is_embedding_model "$model"; then
    printf '[%d/%d] Checking embeddings: %s\n' "$((index + 1))" "$total" "$model"
    if check_embedding_model "$model" "$result_file"; then
      printf '[%d/%d] Passed: %s\n' "$((index + 1))" "$total" "$model"
    else
      failed_models+=("$model")
      printf '[%d/%d] Failed: %s\n' "$((index + 1))" "$total" "$model" >&2
    fi
  else
    printf '[%d/%d] Checking chat/completions: %s\n' "$((index + 1))" "$total" "$model"
    if check_model "$model" "$result_file"; then
      printf '[%d/%d] Passed: %s\n' "$((index + 1))" "$total" "$model"
    else
      failed_models+=("$model")
      printf '[%d/%d] Failed: %s\n' "$((index + 1))" "$total" "$model" >&2
    fi
  fi
done

if (( ${#failed_models[@]} > 0 )); then
  printf 'AI API smoke test failed for %d/%d public models: %s\n' \
    "${#failed_models[@]}" "$total" "${failed_models[*]}" >&2
  exit 1
fi

printf 'AI API smoke test passed for all %d public models.\n' "$total"
