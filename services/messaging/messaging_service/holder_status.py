"""Session-window evidence shared by attached Telegram and WhatsApp readers."""
import json
from pathlib import Path
import stat

# ANYM-896 criterion 6: written before the holder is stopped for a session window.
PLANNED_STOP_FILE='.planned-stop'


def planned_stop(directory,attached_at):
    """`(session_window, planned_end)` from a marker written after this attachment began, else holder_restart."""
    try:
        path=Path(directory)/PLANNED_STOP_FILE
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size>1024 or info.st_mtime<attached_at:return 'holder_restart',None
        value=json.loads(path.read_text())
        end=value.get('planned_end') if isinstance(value,dict) and value.get('reason')=='session_window' else None
        if not isinstance(end,str) or len(end)>40:return 'holder_restart',None
        from datetime import datetime
        return 'session_window',datetime.fromisoformat(end).isoformat()
    except (OSError,ValueError,TypeError):return 'holder_restart',None
