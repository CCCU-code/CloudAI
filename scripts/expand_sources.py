import json
import os
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import select, delete, func
from app.db import Session, init_db, Document, Chunk, Competition, Candidate, Audit
from app.config import ROOT
from app.ingest import ingest_url, parse, uid, extract_candidates
from app.model import embeddings

# One-off migration input. Configure a JSON array of [url, kind] pairs.
SOURCES = json.loads(os.environ.get('CAMPUS_EXPAND_SOURCES', '[]'))
REPAIR_URL = os.environ.get('CAMPUS_REPAIR_SOURCE_URL', '').strip()
init_db()
results=[]
with Session() as s:
    # 修复首份通知内联span切段；只重建未审核候选，保留原始文件和文档ID。
    first=s.scalar(select(Document).where(Document.source_url==REPAIR_URL)) if REPAIR_URL else None
    comp=s.scalar(select(Competition).where(Competition.document_id==first.id)) if first else None
    if first and first.status=='pending_review' and comp and not s.scalar(select(func.count(Candidate.id)).where(Candidate.competition_id==comp.id,Candidate.status!='pending')):
        s.execute(delete(Candidate).where(Candidate.competition_id==comp.id))
        s.execute(delete(Chunk).where(Chunk.document_id==first.id))
        from app.config import DATA,EMBED_MODEL
        _,_,_,blocks,_,_=parse((DATA/'raw'/first.raw_name).read_bytes(),'.html',first.source_url)
        chunks=[Chunk(id=uid(),document_id=first.id,location=loc,text=text) for loc,text in blocks]
        s.add_all(chunks);s.flush()
        for i in range(0,len(chunks),12):
            batch=chunks[i:i+12]
            for c,v in zip(batch,embeddings([first.title+'\n'+c.text for c in batch])):
                c.vector,c.embedding_model=v,EMBED_MODEL
        extract_candidates(s,comp,chunks,first)
        s.add(Audit(id=uid(),action='parser_upgrade',entity_id=first.id,changes={'reason':'合并内联span，保持完整报名条款'}))
        s.commit()
    for url,kind in SOURCES:
        try:
            doc,duplicate=ingest_url(s,url,kind)
            item={'url':url,'id':doc.id,'title':doc.title,'status':doc.status,'duplicate':duplicate,'warnings':doc.warnings,'attachments':doc.attachments}
        except Exception as exc:
            s.rollback();item={'url':url,'error':str(exc)}
        results.append(item)
        (ROOT/'reports'/'source-import.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(item,ensure_ascii=False),flush=True)
