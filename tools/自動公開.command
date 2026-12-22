#!/bin/zsh
# 産学連携サイト：自動公開の開始・停止・取り消し（管理者用）
# Finder でダブルクリックすると開きます。
TOOL="$(cd "$(dirname "$0")" && pwd)/自動公開.py"
auto(){ /usr/bin/python3 "$TOOL" "$1"; }

while true; do
  echo ""
  echo "------------------------------------------------------------"
  echo "  産学連携サイト  自動公開"
  echo "------------------------------------------------------------"
  auto status
  echo ""
  echo "  1) 今すぐ確認する"
  echo "  2) 自動公開を止める"
  echo "  3) 自動公開を始める"
  echo "  4) 最後の自動公開を取り消す"
  echo "  5) 終わる"
  echo ""
  read -r "choice?  番号を入れて Enter： "
  echo ""
  case "$choice" in
    1) auto run ;;
    2) auto stop ;;
    3) auto install ;;
    4) auto undo ;;
    5|"") break ;;
    *) echo "1〜5 の番号を入れてください。" ;;
  esac
done
