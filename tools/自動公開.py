#!/usr/bin/env python3
"""産学連携サイト：先生方の編集を自動で公開する仕組み（管理者用）

このMacの上で10分ごとに動き、OneDrive の編集を見つけて公開する。
普段の Git フォルダには触れず、専用の作業場所（HOME/site）だけを使う。

  前回そろえた状態（refs/auto/base）と OneDrive を比べ、差分だけを
  最新の main に重ねる。OneDrive が古くても、他の更新を巻き戻さない。

使い方： 自動公開.py run | install | start | stop | status | undo
"""
import fcntl
import hashlib

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

ENV = os.environ.get
HOME = Path(ENV("SITE_AUTO_HOME", str(Path.home() / "Library/Application Support/SangakuSiteAuto")))
WORK = Path(ENV("SITE_AUTO_WORK", str(
    Path.home() / "Library/CloudStorage/OneDrive-筑波技術大学・天久保/産学連携サイト編集")))
QUIET = int(ENV("SITE_AUTO_QUIET", "1800"))      # 編集が止まってから公開するまでの秒数
INTERVAL = 600                                   # 確認する間隔（秒）
SITE = HOME / "site"
STATE = HOME / "state.json"
LOG = HOME / "log.txt"
CONTACT = HOME / "contact.txt"
LABEL = "jp.ac.tsukuba-tech.sangaku-site-auto"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
APP = HOME / "サイト自動公開.app"
BASE = "refs/auto/base"
MARK = "Auto-Publish: yes"
GUIDE = "はじめにお読みください.html"

PAGE = re.compile(r"^(index|jma|case-[A-Za-z0-9-]+)\.html$")
IMAGE = re.compile(r"^images/[^/]+\.(jpe?g|png)$", re.I)
PLACEHOLDER = re.compile(
    r"写真の説明を入れてください|ここに取り組みの概要を書いてください|続きがあればここに書いてください|"
    r"を書いてください。|担当教員名|学部◯年生")


class Hold(Exception):
    """人の確認が必要なので公開を止める"""


# ---------------------------------------------------------------- 共通
def git(*args, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["/usr/bin/git", "-C", str(SITE), "-c", "core.quotepath=false", *args],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=300)
    if check and r.returncode:
        raise RuntimeError("git %s: %s" % (args[0], r.stderr.decode("utf-8", "replace").strip()))
    return r


def out(*args):
    return git(*args).stdout.decode("utf-8", "replace").strip()


def log(msg):
    HOME.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def notify(msg):
    log("通知: " + msg.replace("\n", " / "))
    if ENV("SITE_AUTO_NO_NOTIFY"):
        return
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                    'display notification (item 1 of argv) with title "産学連携サイト"',
                    "-e", "end run", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE)


def tracked(rev):
    return out("ls-tree", "-r", "--name-only", rev).splitlines()


def blob(rev, path):
    r = git("show", "%s:%s" % (rev, path), check=False)
    return r.stdout if r.returncode == 0 else None


# ---------------------------------------------------------------- ページの検査
class Page(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=True)
        self.classes, self.images, self.links = set(), [], []
        self.text, self.title, self.unsafe = [], "", []
        self._skip = self._title = False
        self.feed(src)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        self.classes.update(a.get("class", "").split())
        if tag in ("script", "iframe", "object", "embed", "form", "base"):
            self.unsafe.append(tag)
        if tag == "meta" and "http-equiv" in a:
            self.unsafe.append("meta")
        for k, v in a.items():
            if k.startswith("on") or re.sub(r"\s", "", v).lower().startswith("javascript:"):
                self.unsafe.append(k)
        if tag == "img":
            self.images.append(a.get("src", ""))
        if tag == "a":
            self.links.append(a.get("href", ""))
        self._skip = tag in ("style", "script")
        self._title = tag == "title"

    def handle_endtag(self, tag):
        self._skip = self._title = False

    def handle_data(self, d):
        if self._title:
            self.title += d
        elif not self._skip:
            self.text.append(d.strip())

    @property
    def length(self):
        return len("".join(self.text))


def page_name(path, src):
    t = Page(src).title.split("｜")[0].strip()
    return "トップページ" if path == "index.html" else (t or path)


def check_page(path, new, old, files):
    try:
        src = new.decode("utf-8")
    except UnicodeDecodeError:
        raise Hold("%s の文字が壊れています" % path)
    p = Page(src)
    name = page_name(path, src)
    need = {"case-grid"} if path == "index.html" else {"case-header", "case-main", "case-footer"}
    if "</html>" not in src.lower()[-300:] or not p.title.strip() or not need <= p.classes:
        raise Hold("「%s」のページが壊れているようです" % name)
    if p.unsafe:
        raise Hold("「%s」に、編集ツールでは入らないプログラムが含まれています" % name)
    if old is not None:
        o = Page(old.decode("utf-8", "replace"))
        if p.length < o.length * 0.6:
            raise Hold("「%s」の文章が大幅に減っています" % name)
        if path == "index.html" and set(filter(PAGE.match, o.links)) - set(p.links):
            raise Hold("トップページから事例の一覧が減っています")
    if path != "index.html" and PLACEHOLDER.search("".join(p.text)):
        raise Hold("「%s」に、書きかけの見本の文章が残っています" % name)
    for src_ in p.images:
        if not re.match(r"https?:|data:", src_) and src_.split("?")[0] not in files:
            raise Hold("「%s」の写真（%s）が見つかりません" % (name, src_ or "未設定"))
    for href in p.links:
        if PAGE.match(href) and href not in files:
            raise Hold("「%s」から、存在しないページ（%s）へリンクしています" % (name, href))


def check_image(path, data):
    ok = data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
    if not ok or len(data) < 500:
        raise Hold("写真 %s が壊れているようです" % path)
    if len(data) > 15 * 1024 * 1024:
        raise Hold("写真 %s が大きすぎます" % path)


# ---------------------------------------------------------------- OneDrive とのやりとり
def read_work():
    """OneDrive の対象ファイルを読む {相対パス: 中身}"""
    if not (WORK / "index.html").is_file():
        raise Hold("OneDrive の編集フォルダが見つかりません")
    files = {}
    for p in list(WORK.iterdir()) + list((WORK / "images").iterdir()):
        rel = p.relative_to(WORK).as_posix()
        if p.is_file() and (PAGE.match(rel) or IMAGE.match(rel) or rel == "styles.css"):
            files[rel] = p.read_bytes()
    return files


def distribute(rev, seen):
    """rev の内容を OneDrive へ配る。読んだ後に編集されていたら何もせず False"""
    if read_work() != seen:
        return False
    want = {}
    for f in tracked(rev):
        if PAGE.match(f) or IMAGE.match(f) or f in ("styles.css", "editor.html"):
            want[f] = blob(rev, f)
    guide = blob(rev, "tools/" + GUIDE)
    if guide:
        who = CONTACT.read_text(encoding="utf-8").splitlines()[0] if CONTACT.exists() else "担当教員"
        want[GUIDE] = guide.replace(b"__CONTACT__", who.encode("utf-8"))
    for f, data in want.items():
        dst = WORK / f
        if not dst.exists() or dst.read_bytes() != data:
            dst.write_bytes(data)
    return True


# ---------------------------------------------------------------- 本体
def cycle(st):
    git("fetch", "-q", "origin", "main")
    today = time.strftime("%Y-%m-%d")
    if st.get("auth") != today:     # 公開する権限が切れていないか、1日1回確かめる
        git("push", "-q", "--dry-run", "origin", "origin/main:refs/heads/main")
        st["auth"] = today
    main = out("rev-parse", "origin/main")
    base = out("rev-parse", BASE)
    work = read_work()

    git("checkout", "-q", "-f", "--detach", base)
    git("clean", "-fdq")
    basefiles = set(tracked(base))

    changed = []
    for f, data in sorted(work.items()):
        old = (SITE / f).read_bytes() if f in basefiles else None
        if data != old:
            changed.append(f)
    missing = [f for f in basefiles if PAGE.match(f) and f not in work]
    if missing:
        raise Hold("OneDrive からページが消えています（%s）" % "、".join(sorted(missing)))

    # 掲載許可待ちなど、公開しない決まりのファイルは対象外
    changed = [f for f in changed
               if git("check-ignore", "-q", f, check=False).returncode != 0]
    if "styles.css" in changed:
        raise Hold("デザインの設定ファイル（styles.css）が変更されています")

    # どこからもリンクされていない新規ページ（OneDrive の重複コピーなど）と、
    # 使われていない新規写真は公開しない
    index_links = set(Page(work["index.html"].decode("utf-8", "replace")).links)
    stray = [f for f in changed if PAGE.match(f) and f not in basefiles and f not in index_links]
    changed = [f for f in changed if f not in stray]
    used = set()
    for f, data in work.items():
        if PAGE.match(f) and f not in stray:
            used.update(Page(data.decode("utf-8", "replace")).images)
    changed = [f for f in changed if f in basefiles or PAGE.match(f) or f in used]
    if stray and st.get("stray") != stray:
        notify("一覧に載っていないページがあるため、公開していません：" + "、".join(stray))
    st["stray"] = stray

    lost = [f for f in basefiles if IMAGE.match(f) and f in used and f not in work]
    if lost:
        raise Hold("使用中の写真が OneDrive から消えています（%s）" % "、".join(sorted(lost)))

    if not changed:
        st.pop("sig", None)
        st.pop("since", None)
        if main != base:
            if distribute(main, work):
                git("update-ref", BASE, main)
                log("最新のサイトを OneDrive に配りました")
        st["status"] = "変更はありません"
        return

    h = hashlib.sha256()
    for f in changed:
        h.update(f.encode() + b"\0" + hashlib.sha256(work[f]).digest())
    sig = h.hexdigest()
    now = time.time()
    if st.get("sig") != sig:
        st["sig"], st["since"] = sig, now

    files = basefiles | set(changed)
    for f in changed:
        if IMAGE.match(f):
            check_image(f, work[f])
        else:
            check_page(f, work[f], blob(base, f), files)

    if now - st["since"] < QUIET:
        st["status"] = "編集を見つけました。編集が止まって%d分たつと公開します" % (QUIET // 60)
        return

    for f in changed:
        (SITE / f).parent.mkdir(exist_ok=True)
        (SITE / f).write_bytes(work[f])
    git("add", "--", *changed)
    names = [page_name(f, work[f].decode("utf-8")) for f in changed if PAGE.match(f)]
    title = "、".join(names) or "写真"
    git("commit", "-q", "-m", "先生方による編集の自動公開\n\n%s\n\n%s" % ("\n".join(changed), MARK))
    snap = out("rev-parse", "HEAD")
    if git("rebase", "-q", "origin/main", check=False).returncode:
        git("rebase", "--abort", check=False)
        raise Hold("管理者側の更新と、同じ場所が編集されています（%s）" % title)
    new = out("rev-parse", "HEAD")
    if new != main:
        merged = set(tracked(new))
        for f in changed:
            if PAGE.match(f):
                check_page(f, blob(new, f), None, merged)
        git("push", "-q", "origin", "HEAD:refs/heads/main")
        notify("先生方の編集を公開しました：" + title)
        st["last"] = time.strftime("%Y-%m-%d %H:%M ") + title
    # 配る直前に新しい編集が入っていたら、読み取った時点を基準にして次回に任せる
    git("update-ref", BASE, new if distribute(new, work) else snap)
    st.pop("sig", None)
    st.pop("since", None)
    st["status"] = "公開しました"


def locked(fn):
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        return fn()


def run():
    def body():
        st = load()
        key = None
        try:
            cycle(st)
            st["errors"] = 0
        except Hold as e:
            key = str(e)
            st["status"] = "公開を止めています： " + key
        except Exception as e:  # 通信の失敗などは次回やり直す。続くときだけ知らせる
            log("エラー: %s" % e)
            st["errors"] = st.get("errors", 0) + 1
            st["status"] = "うまく動いていません： %s" % e
            if st["errors"] >= 6:
                key = "自動公開がうまく動いていません。「自動公開」ツールで状態をご確認ください"
        if key and (st.get("held") != key or time.time() - st.get("told", 0) > 86400):
            notify(key if st.get("errors") else "公開を止めました。" + key)
            st["told"] = time.time()
        st["held"] = key
        st["checked"] = time.strftime("%Y-%m-%d %H:%M")
        save(st)
    locked(body)


def launchctl(*a):
    return subprocess.run(["/bin/launchctl", *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def running():
    return launchctl("print", "gui/%d/%s" % (os.getuid(), LABEL)).returncode == 0


def prepare(remote):
    """専用の作業場所を作る。OneDrive と公開中の内容がそろっているときだけ始める"""
    HOME.mkdir(parents=True, exist_ok=True)
    if not SITE.exists():
        subprocess.run(["/usr/bin/git", "clone", "-q", "--single-branch", "--branch", "main",
                        remote, str(SITE)], check=True)
    git("fetch", "-q", "origin", "main")
    if git("rev-parse", "-q", "--verify", BASE, check=False).returncode:
        diff = [f for f, d in read_work().items() if blob("origin/main", f) != d]
        if diff:
            sys.exit("OneDrive と公開中の内容が違うため始められません： " + "、".join(diff))
        git("update-ref", BASE, "origin/main")


def install():
    here = Path(__file__).resolve()
    repo = here.parent.parent
    remote = ENV("SITE_AUTO_REMOTE") or subprocess.run(
        ["/usr/bin/git", "-C", str(repo), "remote", "get-url", "origin"],
        check=True, stdout=subprocess.PIPE).stdout.decode().strip()
    locked(lambda: prepare(remote))
    shutil.copyfile(here, HOME / "auto.py")
    if (here.parent / "連絡先.txt").exists():
        shutil.copyfile(here.parent / "連絡先.txt", CONTACT)
    start()


def build_app():
    """OneDrive を読む許可を、この仕組みだけに出してもらうための小さなアプリを作る
    （作り直すと許可も取り直しになるので、あればそのまま使う）"""
    if APP.exists():
        return
    script = ('do shell script "/usr/bin/python3 -B " & quoted form of "%s" & " run"'
              % (HOME / "auto.py"))
    subprocess.run(["/usr/bin/osacompile", "-o", str(APP), "-e", script], check=True)
    info = APP / "Contents/Info.plist"
    with open(info, "rb") as f:
        d = plistlib.load(f)
    d.update({
        "CFBundleIdentifier": LABEL, "CFBundleName": "サイト自動公開", "LSUIElement": True,
        "NSFileProviderDomainUsageDescription":
            "先生方が編集したページを OneDrive から読み取り、公開後の内容を配るために使います。",
    })
    with open(info, "wb") as f:
        plistlib.dump(d, f)
    subprocess.run(["/usr/bin/codesign", "--force", "--deep", "-s", "-", str(APP)],
                   check=True, stderr=subprocess.DEVNULL)


def start():
    build_app()
    exe = next((APP / "Contents/MacOS").iterdir())
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": [str(exe)],
            "StartInterval": INTERVAL, "RunAtLoad": True, "ProcessType": "Background",
            "StandardOutPath": str(HOME / "launchd.log"),
            "StandardErrorPath": str(HOME / "launchd.log"),
        }, f)
    if running():
        launchctl("bootout", "gui/%d/%s" % (os.getuid(), LABEL))
        time.sleep(1)
    r = launchctl("bootstrap", "gui/%d" % os.getuid(), str(PLIST))
    if r.returncode:
        sys.exit("開始できませんでした： " + r.stderr.decode())
    print("自動公開を始めました。")


def stop():
    if running():
        launchctl("bootout", "gui/%d/%s" % (os.getuid(), LABEL))
    if PLIST.exists():
        PLIST.unlink()      # 再起動後も止まったままにする
    print("自動公開を止めました。")


def status():
    st = load()
    print("  自動公開　　： " + ("動いています" if running() else "止まっています"))
    print("  状態　　　　： " + st.get("status", "まだ動いていません"))
    print("  最後に確認　： " + st.get("checked", "なし"))
    print("  最後に公開　： " + st.get("last", "なし"))


def undo():
    def body():
        git("fetch", "-q", "origin", "main")
        c = out("log", "-1", "--format=%H", "--grep=^" + MARK, "origin/main")
        if not c or git("log", "-1", "--format=%H", "--grep=This reverts commit " + c,
                        "origin/main").stdout.strip():
            print("取り消せる自動公開はありません。")
            return
        print(out("log", "-1", "--date=format:%Y-%m-%d %H:%M", "--format=  %cd に公開した内容：", c))
        for f in out("show", "--format=", "--name-only", c).splitlines():
            print("    " + (page_name(f, blob(c, f).decode("utf-8")) if PAGE.match(f) else f))
        if input("  この公開を取り消しますか？ (y/n)： ").strip().lower() != "y":
            print("そのままにしました。")
            return
        git("checkout", "-q", "-f", "--detach", "origin/main")
        if git("revert", "--no-edit", c, check=False).returncode:
            git("revert", "--abort", check=False)
            sys.exit("後から別の変更が重なっているため、自動では取り消せません。")
        git("push", "-q", "origin", "HEAD:refs/heads/main")
        log("取り消し: " + c)
        print("取り消しました。数分でサイトに反映され、次の確認のときに OneDrive も元に戻ります。")
    locked(body)


if __name__ == "__main__":
    cmds = dict(run=run, install=install, start=start, stop=stop, status=status, undo=undo)
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()
