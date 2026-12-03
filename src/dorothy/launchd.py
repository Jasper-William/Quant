import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

def generate(s):
    out=s.home/'infrastructure/launchd'
    out.mkdir(parents=True,exist_ok=True)
    for service,args in [('api',['serve']),('scheduler',['scheduler'])]:
        plist={'Label':'local.dorothy.'+service,'ProgramArguments':[sys.executable,'-m','dorothy.cli',*args], 'WorkingDirectory':str(s.home),'EnvironmentVariables':{'DOROTHY_HOME':str(s.home),'POLARS_MAX_THREADS':'2','OPENBLAS_NUM_THREADS':'2'},'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':30,'ProcessType':'Background','LowPriorityIO':True,'Nice':10,'StandardOutPath':str(s.home/f'logs/{service}.out.log'),'StandardErrorPath':str(s.home/f'logs/{service}.err.log')}
        # Proxy remains an explicit user-controlled environment setting, never a global system change.
        proxy=s.secret('HTTPS_PROXY')
        if proxy: plist['EnvironmentVariables']['HTTPS_PROXY']=proxy
        path=out/f'local.dorothy.{service}.plist'
        path.write_bytes(plistlib.dumps(plist))
    return str(out)

def control(s, action):
    domain=f'gui/{os.getuid()}'
    if action=='start':
        generate(s)
        for service in ('api','scheduler'):
            path=s.home/f'infrastructure/launchd/local.dorothy.{service}.plist'
            existing=subprocess.run(['launchctl','print',domain+'/local.dorothy.'+service],capture_output=True)
            if existing.returncode==0: continue
            result=subprocess.run(['launchctl','bootstrap',domain,str(path)],capture_output=True,text=True)
            if result.returncode: raise RuntimeError('LaunchAgent 加载失败；请查看 launchctl print gui/$(id -u)/local.dorothy.'+service)
    else:
        for service in ('api','scheduler'):
            label=domain+'/local.dorothy.'+service
            subprocess.run(['launchctl','bootout',label],check=False,capture_output=True)
            for _ in range(100):
                if subprocess.run(['launchctl','print',label],capture_output=True).returncode: break
                time.sleep(0.1)
            else: raise RuntimeError('服务停止尚未完成，请稍后重试')
    return {'action':action,'domain':domain}
