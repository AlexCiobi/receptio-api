#!/usr/bin/env bash
# Deploy (or redeploy) the phone agent to LiveKit Cloud.
#   scripts/deploy_phone.sh          first time: lk agent create
#   scripts/deploy_phone.sh update   later: lk agent deploy
# Secrets come from .env (only the keys the agent needs) and are injected as
# environment variables; nothing secret is baked into the image.
set -euo pipefail
cd "$(dirname "$0")/.."
build=$(mktemp -d)
rsync -a --exclude '.venv*' --exclude '__pycache__' --exclude '.git' --exclude 'tests' app requirements.txt requirements-phone.txt "$build/"
cp deploy/phone/Dockerfile "$build/Dockerfile"
# lk looks for livekit-agents in requirements.txt: one flat file in the build.
{ cat requirements.txt; grep -vE '^(-r|#)' requirements-phone.txt; } | grep -vE '^\s*$' > "$build/requirements.txt"
rm -f "$build/requirements-phone.txt"
grep -E '^(DATABASE_URL|LIVEKIT_INFERENCE_API_KEY|LIVEKIT_INFERENCE_API_SECRET|ANTHROPIC_API_KEY|CARTESIA_API_KEY|ELEVENLABS_API_KEY|SONIOX_API_KEY|DEEPGRAM_API_KEY|PHONE_[A-Z_]+|VOICE_[A-Z_]+|SUPABASE_URL|SUPABASE_SERVICE_ROLE_KEY)=' .env | grep -vE '=$' > "$build/agent.secrets"
set -a; source <(grep -E '^LIVEKIT_(URL|API_KEY|API_SECRET)=' .env); set +a
cd "$build"
if [[ "${1:-}" == "update" ]]; then
  cp "$OLDPWD/deploy/phone/livekit.toml" . 2>/dev/null || true
  lk agent deploy --secrets-file agent.secrets -y
else
  lk agent create --secrets-file agent.secrets --region eu-central -y
  cp livekit.toml "$OLDPWD/deploy/phone/livekit.toml" 2>/dev/null || true
fi
rm -f agent.secrets
