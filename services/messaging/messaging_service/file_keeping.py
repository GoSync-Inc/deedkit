"""What an agent decides about one original on the server's disk: keep it for good, no longer, or not needed (ANYM-1017).

A kept original is the operator's pin of file_lifecycle: no retention rule removes it. Kept files may take a tenth of the
disk together (media_policy.disk_plan). `discard` only makes the file due at the next cleanup pass, whose rule still
decides: unprocessed files and the only copy of a WhatsApp photo or document stay. Any later read cancels it.
"""
import shutil

from .file_lifecycle import lifecycle_lock
from .media_policy import disk_plan
from .policy import scope_filter,targets

CHOICES=('keep','normal','discard')
LISTED=20
DISCARDED="'epoch'::timestamptz"  # last_accessed_at of a discarded original; touch_original replaces it


def writable(c):
    """False until the gateway role file with the three column grants is applied."""
    return c.execute('''SELECT bool_and(has_column_privilege('public.attachment_residency',name,'UPDATE')) AS ok
        FROM unnest(ARRAY['pinned','last_accessed_at','updated_at']) AS name''').fetchone()['ok']


def kept_mark(c,digest):
    """`kept: true` for a file read; absent otherwise."""
    row=c.execute('SELECT pinned FROM attachment_residency WHERE digest=%s',(digest,)).fetchone()
    return {'kept':True} if row and row['pinned'] else {}


def kept(store,c,p):
    """Use of the shared limit, and the caller's own view of the largest kept files."""
    # A file whose every message was deleted no longer counts: nobody could list or free it.
    used=c.execute('''SELECT count(*) AS files,coalesce(sum(r.bytes),0)::bigint AS bytes FROM attachment_residency r WHERE r.pinned
        AND EXISTS(SELECT FROM attachments a JOIN messages m ON m.id=a.message WHERE a.digest=r.digest AND a.active AND NOT m.deleted)''').fetchone()
    where,args=scope_filter(p,'m')
    rows=c.execute('''SELECT * FROM (SELECT DISTINCT ON (r.digest) a.id AS attachment_id,a.filename,a.mime,r.bytes,m.chat AS chat_id,m.sent_at
        FROM attachment_residency r JOIN attachments a ON a.digest=r.digest JOIN messages m ON m.id=a.message
        WHERE r.pinned AND a.active AND NOT m.deleted AND '''+where+''' ORDER BY r.digest,m.sent_at DESC) f
        ORDER BY bytes DESC,attachment_id LIMIT %s''',[*args,LISTED]).fetchall()
    targets(p,[r['attachment_id'] for r in rows])
    return {'kept_count':used['files'],'kept_bytes':used['bytes'],
        'limit_bytes':disk_plan(shutil.disk_usage(store.files).total)['keep_limit'],'kept_files':[dict(r) for r in rows]}


def choose(store,c,p,attachment_id,choice):
    """Apply the choice to an attachment the caller may download; the answer's `retention` block.

    states: keep, normal, discard; after_download (nothing stored yet: ask again once it is ready); limit_reached (nothing
    changed: free one of kept_files with normal or discard); shared (nothing changed: the same file is also in a chat this
    key cannot read, and its mark counts there too); unavailable (this server's role file is older)."""
    from .store import APIError
    lifecycle_lock(c)
    where,args=scope_filter(p,'m')
    row=c.execute('''SELECT a.digest,r.bytes,r.pinned FROM media_jobs j JOIN messages m ON m.id=j.message
        LEFT JOIN attachments a ON a.id=j.id AND a.active LEFT JOIN attachment_residency r ON r.digest=a.digest
        WHERE j.id=%s AND NOT m.deleted AND j.state<>'superseded' AND '''+where,[attachment_id,*args]).fetchone()
    if row is None:raise APIError('not_found',404)
    targets(p,[attachment_id])
    if not writable(c):return {'state':'unavailable'}
    if row['bytes'] is None:return {'state':'after_download' if choice=='keep' else 'normal'}
    if choice=='keep' and not row['pinned']:
        use=kept(store,c,p)
        if use['kept_bytes']+row['bytes']>use['limit_bytes']:return {'state':'limit_reached','file_bytes':row['bytes'],**use}
    if choice!='keep' and c.execute('''SELECT count(*) AS n FROM attachments a JOIN messages m ON m.id=a.message
            WHERE a.digest=%s AND a.active AND NOT m.deleted''',(row['digest'],)).fetchone()['n']>c.execute(
            'SELECT count(*) AS n FROM attachments a JOIN messages m ON m.id=a.message WHERE a.digest=%s AND a.active AND NOT m.deleted AND '
            +where,[row['digest'],*args]).fetchone()['n']:
        return {'state':'shared','note':'Nothing changed: the same file is also in a chat this key cannot read.'}
    c.execute('UPDATE attachment_residency SET pinned=%s,updated_at=clock_timestamp()'
        +',last_accessed_at='+(DISCARDED if choice=='discard' else 'CASE WHEN last_accessed_at='+DISCARDED+' THEN clock_timestamp() ELSE last_accessed_at END')+' WHERE digest=%s',(choice=='keep',row['digest']))
    return {'state':choice,**kept(store,c,p)}
