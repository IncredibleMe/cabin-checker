#!/bin/zsh
cd "$(dirname "$0")"
# Στοιχεία email (SMTP_USER, SMTP_PASSWORD, EMAIL_TO), αν υπάρχει το αρχείο
[ -f email.env ] && set -a && source ./email.env && set +a
exec ./.venv/bin/python -u cabin_checker.py "$@"
