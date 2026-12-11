# Loaded by the remote-only shell profile after its persistent workspace mounts.
if [ -n "${NEEDY_PROJECT_CWD:-}" ]; then
  builtin cd -- "$NEEDY_PROJECT_CWD" || exit
fi
if [ -f "$HOME/.bashrc" ]; then
  . "$HOME/.bashrc"
fi
