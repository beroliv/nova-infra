#!/usr/bin/env bash

# Phase 12: install the managed operations helpers.

readonly NOVA_PHASE12_SOURCE_RELATIVE_PATH="scripts/dup"
readonly NOVA_PHASE12_TARGET_PATH="/usr/local/bin/dup"

nova_phase12_install_helper() {
  local source_file="$1" target="$2" temporary_file target_dir
  target_dir="$(dirname "$target")"
  if [[ -L "$target" || ( -e "$target" && ! -f "$target" ) ]]; then
    nova_phase1_error "Operations helper target is unsafe: $target"
    return 1
  fi
  if [[ ! -f "$source_file" || -L "$source_file" ]]; then
    nova_phase1_error "Operations helper source file is missing or unsafe."
    return 1
  fi
  mkdir -p -- "$target_dir"
  temporary_file="$(mktemp "${target}.candidate.XXXXXX")"
  cp -- "$source_file" "$temporary_file"
  chmod 0755 -- "$temporary_file"
  chown root:root -- "$temporary_file"
  if [[ -f "$target" ]] && cmp -s -- "$temporary_file" "$target"; then
    rm -f -- "$temporary_file"
  else
    mv -f -- "$temporary_file" "$target"
  fi
  chmod 0755 -- "$target"
  chown root:root -- "$target"
  nova_phase1_ok "Operations helper installed at ${target}."
}

nova_phase12_main() {
  nova_phase1_info "Phase 12 operations helpers"
  command -v python3 >/dev/null || {
    nova_phase1_error "Python 3 is required for infractl."
    return 1
  }
  nova_phase12_install_helper "${NOVA_INSTALLER_DIR}/${NOVA_PHASE12_SOURCE_RELATIVE_PATH}" "$NOVA_PHASE12_TARGET_PATH"
  nova_phase12_install_helper "${NOVA_INSTALLER_DIR}/scripts/infractl" /usr/local/bin/infractl
}
