@echo off
REM ============================================================
REM  GeM bid tracker - daily update
REM  Scrapes from THIS machine (Indian IP), then pushes to
REM  GitHub Pages. GitHub's runners cannot reach GeM.
REM ============================================================
setlocal
cd /d "%~dp0"

echo. >> update.log
echo ======== [%date% %time%] start ======== >> update.log

REM ---- Find Python ------------------------------------------------
REM If auto-detect fails, edit the "set PY=" line below to the full path, e.g.
REM   set PY="C:\Users\you\AppData\Local\Programs\Python\Python312\python.exe"
set PY=
if not defined PY (py -3 --version >nul 2>&1 && set PY=py -3)
if not defined PY (python --version >nul 2>&1 && set PY=python)
if not defined PY (
  echo [%date% %time%] PYTHON NOT FOUND - install Python or set PY in update.bat >> update.log
  exit /b 1
)
echo using: %PY% >> update.log

%PY% gem_bids_scraper.py "laptop" "notebook"      >> update.log 2>&1
%PY% gem_bids_scraper.py "desktop computer"       >> update.log 2>&1
%PY% gem_bids_scraper.py "server" "all in one pc" >> update.log 2>&1
%PY% gem_bids_scraper.py "workstation"            >> update.log 2>&1

REM Read bid PDFs you saved by hand (Downloads\GeM-Bidding-*.pdf or pdfs\) for
REM exact computer counts -> bid_items.json, and rewrite pdfs\needed.html.
REM Automatic PDF download is OFF (GeM captcha); set GEM_PDF_AUTO=1 to retry it.
REM Takes about a second. A failure here never stops the run.
%PY% gem_items.py >> update.log 2>&1

REM Move bids closed >90 days ago into bids-archive.csv so bids.csv does
REM not grow without limit. Nothing is deleted; the archive is committed too.
%PY% archive.py --days 90 >> update.log 2>&1

%PY% build_dashboard.py >> update.log 2>&1
if errorlevel 1 (
  echo [%date% %time%] BUILD FAILED - nothing pushed >> update.log
  exit /b 1
)

if not exist docs mkdir docs
copy /y dashboard.html docs\index.html >nul
copy /y bids.csv       docs\bids.csv   >nul

git add bids.csv bids.json bids-archive.csv bid_items.json docs >> update.log 2>&1
git diff --staged --quiet
if not errorlevel 1 (
  echo [%date% %time%] no changes to push >> update.log
  goto :done
)

git commit -m "data: %date%" >> update.log 2>&1

REM Remote may have moved (e.g. edits made on github.com). Rebase onto it
REM first; generated files always resolve in favour of our fresh copy.
git fetch origin >> update.log 2>&1
REM --autostash: uncommitted code edits (e.g. a changed .py) must not block the push
git rebase --autostash origin/main >> update.log 2>&1
if errorlevel 1 (
  echo [%date% %time%] rebase conflict - taking local generated files >> update.log
  git checkout --ours bids.csv bids.json bids-archive.csv bid_items.json docs/index.html docs/bids.csv >> update.log 2>&1
  git add bids.csv bids.json bids-archive.csv bid_items.json docs >> update.log 2>&1
  git -c core.editor=true rebase --continue >> update.log 2>&1
  if errorlevel 1 (
    git rebase --abort >> update.log 2>&1
    echo [%date% %time%] PUSH FAILED - rebase unrecoverable, fix by hand >> update.log
    exit /b 1
  )
)

git push >> update.log 2>&1
if errorlevel 1 (
  echo [%date% %time%] PUSH FAILED - dashboard is STALE on GitHub >> update.log
  echo    common cause: git credentials not cached for this account >> update.log
  exit /b 1
)
echo [%date% %time%] pushed OK >> update.log

:done
endlocal
