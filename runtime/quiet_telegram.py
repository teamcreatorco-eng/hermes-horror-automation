"""Quiet Telegram display settings and a focused update command for existing installs."""
from pathlib import Path
import json
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
POLICY=('Telegram: work silently during checks, clicks, polling and recoverable retries. '
        'Send only required user choices, brief status updates via runtime/notifications.py, final delivery, '
        'or an actionable error with its fix. No tool logs, running commentary, extra confirmation replies, or repeated heartbeats. '
        'When a Telegram card, gallery, or final video was already sent by a CLI tool or runtime/notifications.py, respond with [[SILENT]] so no duplicate reply is sent. '
        'Keep ordinary replies to one short sentence; requested scripts and deliverables are exceptions.')


def configure(config):
    skills=config.setdefault('skills',{})
    if not isinstance(skills,dict):raise ValueError('Skills settings must be a mapping')
    skills['creation_nudge_interval']=0
    playwright=config.get('mcp_servers',{}).get('playwright')
    if isinstance(playwright,dict):
        filters=playwright.setdefault('tools',{})
        if not isinstance(filters,dict):raise ValueError('Browser tool filters must be a mapping')
        filters['exclude']=sorted(set(filters.get('exclude',[]))|{'browser_run_code','browser_run_code_unsafe'})
    def section(parent,key):
        if parent.get(key) is None:parent[key]={}
        if not isinstance(parent[key],dict):raise ValueError('Display settings must be mappings')
        return parent[key]
    telegram=section(section(section(config,'display'),'platforms'),'telegram')
    telegram.update(tool_progress='off',interim_assistant_messages=False,
                    long_running_notifications=False,busy_ack_detail=False,
                    streaming=False,show_reasoning=False)
    tg_platform=section(section(config,'platforms'),'telegram')
    tg_platform['gateway_restart_notification']=False
    return config


def apply_existing():
    import shutil
    import yaml
    home=ROOT/'.local/hermes-home';file=home/'config.yaml'
    if not file.is_file():raise RuntimeError('Finish onboarding first; quiet Telegram defaults are applied automatically to new installs.')
    config=configure(yaml.safe_load(file.read_text(encoding='utf-8')) or {})
    temporary=file.with_suffix('.yaml.tmp')
    temporary.write_text(yaml.safe_dump(config,sort_keys=False,allow_unicode=True),encoding='utf-8')
    temporary.replace(file)
    skill=home/'skills/horror-studio/SKILL.md';skill.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(ROOT/'skills/horror-studio/SKILL.md',skill)
    soul=home/'SOUL.md'
    start='<!-- horror-studio:quiet-telegram:start -->';end='<!-- horror-studio:quiet-telegram:end -->'
    text=soul.read_text(encoding='utf-8') if soul.exists() else ''
    block=start+'\n## Quiet Telegram updates\n'+POLICY+'\n'+end
    pattern=re.escape(start)+r'.*?'+re.escape(end)
    text=re.sub(pattern,lambda _:block,text,count=1,flags=re.S) if start in text and end in text else text.rstrip()+'\n\n'+block+'\n'
    soul.write_text(text,encoding='utf-8')
    print(json.dumps({'configured':True,'telegram_updates':'milestones, required choices, final delivery and actionable errors','restart_idle_gateway_to_apply':True}))


if __name__=='__main__':
    try:apply_existing()
    except (RuntimeError,OSError,ValueError):
        print('Could not apply quiet Telegram settings. Finish onboarding and use the installed runtime Python; no gateway was restarted.',file=sys.stderr)
        sys.exit(1)
