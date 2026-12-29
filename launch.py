import sys, subprocess, os, socket, time, webbrowser, venv, platform
from pathlib import Path
os.chdir(Path(__file__).resolve().parent)
if sys.version_info < (3,11):
    sys.exit("请安装 Python 3.12 后重试 https://www.python.org/downloads/")
with socket.socket() as s:
    if s.connect_ex(('127.0.0.1',int(os.environ.get('BIT_TEST_PORT','8765')))) == 0:
        sys.exit("8765 端口已占用，请检查是否已打开 BitPublisher。")
env=Path('.venv')
exe=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
if not exe.exists():
    venv.create(str(env),with_pip=True)
if not (env/'ready').exists():
    offline=Path('wheels').exists() and sys.platform=='darwin' and platform.machine()=='arm64' and sys.version_info[:2]==(3,12)
    opts=['--no-index','--find-links=wheels'] if offline else []
    subprocess.check_call([str(exe),'-m','pip','install',*opts,'-r','requirements.txt'])
    subprocess.check_call([str(exe),'-c','import fastapi,uvicorn,multipart,playwright.async_api'])
    (env/'ready').touch()
port=int(os.environ.get('BIT_TEST_PORT','8765'))
proc=subprocess.Popen([str(exe),'-m','uvicorn','server:app','--app-dir','app','--host','127.0.0.1','--port',str(port),'--no-access-log'])
try:
    for i in range(150):
        if proc.poll() is not None: sys.exit(proc.returncode)
        with socket.socket() as s:
            if s.connect_ex(('127.0.0.1',port))==0: break
        time.sleep(.2)
    url=f'http://127.0.0.1:{port}/console'
    print(url,flush=True)
    if not os.environ.get('BIT_TEST_PORT'):webbrowser.open(url)
    proc.wait()
except KeyboardInterrupt:
    pass
finally:
    if proc.poll() is None:proc.terminate()
