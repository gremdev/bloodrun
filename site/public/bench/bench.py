"""Time to first text and idle cost of terminal coding agents. macOS, Python 3 only."""
import os,pty,sys,time,select,re,struct,fcntl,termios,signal,tempfile,subprocess,json,shutil,statistics as st
ESC=re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[P_^][^\x1b]*\x1b\\|[()][A-Z0-9]|[=>78cDEHMNOZ])')
def reply(fd,b):   # answer the questions a normal terminal answers
    o=b''
    if b'\x1b[c' in b or b'\x1b[0c' in b: o+=b'\x1b[?62;22c'
    if b'\x1b[6n' in b: o+=b'\x1b[1;1R'
    if b'\x1b]11;?' in b: o+=b'\x1b]11;rgb:0a0a/0a0a/0a0a\x1b\\'
    if b'\x1b]10;?' in b: o+=b'\x1b]10;rgb:e0e0/e0e0/e0e0\x1b\\'
    if b'\x1b[>0q' in b or b'\x1b[>q' in b: o+=b'\x1bP>|bench 1\x1b\\'
    if b'\x1b[?u' in b: o+=b'\x1b[?0u'
    if o: os.write(fd,o)
def start(cmd):
    home=tempfile.mkdtemp(prefix='bh-'); work=os.path.join(home,'work'); os.mkdir(work)
    env={'HOME':home,'PATH':os.environ['PATH'],'TERM':'xterm-256color','COLORTERM':'truecolor','LANG':'en_US.UTF-8','SHELL':'/bin/zsh','USER':'bench','DISABLE_AUTOUPDATER':'1','TMPDIR':home}
    t=time.perf_counter(); pid,fd=pty.fork()
    if pid==0:
        os.chdir(work); os.execvpe(cmd[0],cmd,env)
    fcntl.ioctl(fd,termios.TIOCSWINSZ,struct.pack('HHHH',30,120,0,0))
    return pid,fd,t,home
def pump(fd,until,stop=None):
    buf=b''
    while time.perf_counter()<until:
        r,_,_=select.select([fd],[],[],0.02 if stop is None else 0.002)
        if r:
            try: b=os.read(fd,65536)
            except OSError: break
            buf+=b; reply(fd,b)
            if stop and stop(buf): return buf,time.perf_counter()
    return buf,None
def text(b): return len(re.sub(rb'[\s\x00-\x1f]',b'',ESC.sub(b'',b)))
def tree(pid,home):
    rows=[l.split(None,2) for l in subprocess.run(['ps','-axo','pid=,ppid=,command='],capture_output=True,text=True).stdout.splitlines()]
    kids={pid}
    for _ in range(8):
        for r in rows:
            if int(r[1]) in kids: kids.add(int(r[0]))
    for r in rows:   # detached helpers started in this home
        if home in (r[2] if len(r)>2 else ''): kids.add(int(r[0]))
    e=subprocess.run(['ps','-axEwwo','pid=,command='],capture_output=True,text=True).stdout
    for l in e.splitlines():
        if 'HOME='+home in l: kids.add(int(l.split(None,1)[0]))
    return [k for k in kids if k!=os.getpid()]
def cpu(ps):
    o=subprocess.run(['ps','-o','time=','-p',','.join(map(str,ps))],capture_output=True,text=True).stdout.split(); s=0
    for x in o:
        p=x.split(':'); s+=sum(float(v)*60**i for i,v in enumerate(reversed(p)))
    return s
def foot(ps):
    tot=0
    for p in ps:
        o=subprocess.run(['footprint',str(p)],capture_output=True,text=True).stdout
        m=re.search(r'Footprint:\s*([\d.]+)\s*(KB|MB|GB)',o)
        if m: tot+=float(m[1])*{'KB':1/1024,'MB':1,'GB':1024}[m[2]]
    return tot
def kill(pid,fd,home):
    for p in tree(pid,home):
        try: os.kill(p,signal.SIGKILL)
        except OSError: pass
    try: os.waitpid(pid,0)
    except OSError: pass
    os.close(fd); shutil.rmtree(home,ignore_errors=True)
def first(cmd):
    pid,fd,t,home=start(cmd); b,at=pump(fd,t+20,lambda b:text(b)>=20); kill(pid,fd,home); return (at-t)*1000 if at else None
def idle(cmd):
    pid,fd,t,home=start(cmd); b,_=pump(fd,t+15); ps=tree(pid,home); c0=cpu(ps); b2,_=pump(fd,time.perf_counter()+15); c1=cpu(ps); ps=tree(pid,home); m=foot(ps); kill(pid,fd,home)
    return {'mb':round(m,1),'cpu':round((c1-c0)/15*100,2),'procs':len(ps),'bytes':len(b2),'sample':ESC.sub(b'',b)[-160:].decode('utf8','replace')}
if __name__=='__main__':
    tools=json.load(open(sys.argv[2])); mode=sys.argv[1]
    if mode=='start':
        runs={k:[] for k in tools}
        for i in range(int(sys.argv[3])+1):
            for k,c in tools.items():
                v=first(c)
                if i: runs[k].append(v)      # first round only warms the disk cache
        for k,v in runs.items():
            ok=sorted(x for x in v if x is not None); print(k,'n',len(ok),'median',round(st.median(ok),1) if ok else None,'min',round(ok[0],1) if ok else None,'max',round(ok[-1],1) if ok else None,flush=True)
    else: print(sys.argv[3],json.dumps(idle(tools[sys.argv[3]])),flush=True)
