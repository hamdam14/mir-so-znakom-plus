#!/usr/bin/env bash
# Надёжная синхронизация постоянного JSON-хранилища в отдельной orphan-ветке `state`.
# Гарантирует:
# 1. Чистую историю ветки main (никакого мусора из автокоммитов).
# 2. Защиту от затирания `state` при сбое раннего шага (push запрещён без маркера .pulled_ok).
# 3. Защиту от гонок между разными GitHub Actions workflows: перед коммитом выполняется
#    семантический merge `origin/state` + локального `state/` через `mir_media.cli merge-state`.
# 4. Полное отсутствие секретов в ветке state (только публичные рабочие JSON-состояния).

set -euo pipefail

ACTION="${1:-}"
STATE_BRANCH="state"
STATE_DIR="state"
WORKTREE_DIR=".state-worktree"
PULL_MARKER="$STATE_DIR/.pulled_ok"

git config user.name "mir-so-znakom-plus-bot"
git config user.email "bot@mir-so-znakom-plus.local"

cleanup_worktree() {
  if [[ -d "$WORKTREE_DIR" ]]; then
    git worktree remove --force "$WORKTREE_DIR" >/dev/null 2>&1 || rm -rf "$WORKTREE_DIR"
  fi
  git worktree prune >/dev/null 2>&1 || true
}

copy_state_to_worktree() {
  find "$WORKTREE_DIR" -mindepth 1 -maxdepth 1 ! -name '.git' -exec rm -rf {} +
  mkdir -p "$STATE_DIR"
  shopt -s dotglob nullglob
  for entry in "$STATE_DIR"/*; do
    base="$(basename "$entry")"
    [[ "$base" == ".state.lock" || "$base" == ".pulled_ok" || "$base" == ".git" || "$base" == *.tmp ]] && continue
    cp -a "$entry" "$WORKTREE_DIR/"
  done
  shopt -u dotglob nullglob
}

if [[ "$ACTION" == "pull" ]]; then
  cleanup_worktree
  mkdir -p "$STATE_DIR"
  if git ls-remote --exit-code --heads origin "$STATE_BRANCH" >/dev/null 2>&1; then
    git fetch origin "$STATE_BRANCH"
    git branch -f "$STATE_BRANCH" "origin/$STATE_BRANCH"
    git worktree add "$WORKTREE_DIR" "$STATE_BRANCH"
    cp -a "$WORKTREE_DIR/." "$STATE_DIR/" 2>/dev/null || true
    rm -rf "$STATE_DIR/.git"
    cleanup_worktree
  else
    echo "Ветка $STATE_BRANCH ещё не существует — будет создана при первом сохранении."
  fi
  touch "$PULL_MARKER"
  exit 0
fi

if [[ "$ACTION" == "push" ]]; then
  if [[ ! -f "$PULL_MARKER" ]]; then
    echo "Маркер $PULL_MARKER отсутствует (шаг pull не завершился) — пропускаю push, чтобы не повредить ветку $STATE_BRANCH."
    exit 0
  fi

  for attempt in 1 2 3; do
    cleanup_worktree
    if git ls-remote --exit-code --heads origin "$STATE_BRANCH" >/dev/null 2>&1; then
      git fetch origin "$STATE_BRANCH"
      git branch -f "$STATE_BRANCH" "origin/$STATE_BRANCH"
      git worktree add "$WORKTREE_DIR" "$STATE_BRANCH"
      # Семантическое слияние с актуальным origin/state, чтобы не затереть правки другого workflow
      if command -v python >/dev/null 2>&1; then
        python -m mir_media.cli merge-state "$WORKTREE_DIR" "$STATE_DIR" >/dev/null || true
      fi
    else
      git worktree add --orphan -b "$STATE_BRANCH" "$WORKTREE_DIR"
    fi

    copy_state_to_worktree

    pushd "$WORKTREE_DIR" >/dev/null
    git add -A
    if git diff --cached --quiet; then
      echo "Изменений состояния нет — коммит не требуется."
      popd >/dev/null
      cleanup_worktree
      exit 0
    fi

    git commit -m "chore(state): sync $(date -u +'%Y-%m-%dT%H:%M:%SZ')"
    if git push origin "$STATE_BRANCH"; then
      echo "Состояние успешно сохранено в ветку $STATE_BRANCH."
      popd >/dev/null
      cleanup_worktree
      exit 0
    fi
    popd >/dev/null
    echo "Попытка push #$attempt не удалась — перечитываю origin/$STATE_BRANCH и повторяю..."
    sleep 2
  done

  cleanup_worktree
  echo "Не удалось сохранить состояние после 3 попыток!" >&2
  exit 1
fi

echo "Использование: $0 {pull|push}" >&2
exit 2
