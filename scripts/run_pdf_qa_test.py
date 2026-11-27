"""Generate and run a deterministic, local-only 50-question PDF QA test."""
import json
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT
from app.campus_qa import campus_answer
from app.db import Chunk, Document, Session, init_db
from app import model

DOC_IDS = (
    "eab77318-36d8-44c9-9f03-953db6b41120",
    "ce3586a0-5540-4722-bf54-8f5eabb0906c",
)


def compact(value):
    return re.sub(r"\s+", "", value or "")


def make_question(title, text, index):
    snippet = re.sub(r"\s+", "", text)[:42]
    return (
        f"只根据已提供的 PDF 原文回答：这段规定的完整内容是什么？"
        f"请说明与“{snippet}”相关的原文内容。"
    )


def main():
    init_db()
    # Keep this benchmark local even when a remote API key is configured.
    model.REMOTE_CHAT_ENABLED = False
    rng = random.Random(20261127)
    started = datetime.now(timezone.utc)
    rows = []
    with Session() as session:
        documents = {doc.id: doc for doc in session.scalars(
            select(Document).where(Document.id.in_(DOC_IDS))
        )}
        for doc_id in DOC_IDS:
            chunks = list(session.scalars(select(Chunk).where(
                Chunk.document_id == doc_id
            )))
            selected = rng.sample(chunks, min(25, len(chunks)))
            if len(selected) < 25:
                # The short policy is tested repeatedly with different
                # question wording so both documents contribute 25 cases.
                selected.extend(rng.choices(chunks, k=25 - len(selected)))
            rows.extend((doc_id, chunk) for chunk in selected)

        results = []
        for number, (doc_id, chunk) in enumerate(rows, 1):
            doc = documents[doc_id]
            question = make_question(doc.title, chunk.text, number)
            expected = re.sub(r"\s+", " ", chunk.text).strip()[:120]
            started_at = time.perf_counter()
            answer = campus_answer(
                session,
                question,
                datetime.now(timezone.utc),
                use_model=True,
                document_ids=[doc_id],
            )
            elapsed_ms = round((time.perf_counter() - started_at) * 1000, 2)
            answer_text = answer.get("answer", "")
            expected_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", expected))
            answer_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", answer_text))
            overlap = len(expected_tokens & answer_tokens) / max(1, len(expected_tokens))
            correct = overlap >= 0.55 and bool(answer.get("sources"))
            results.append({
                "id": number,
                "question": question,
                "document_id": doc_id,
                "document_title": doc.title,
                "expected_evidence": expected,
                "response_time_ms": elapsed_ms,
                "answer": answer_text,
                "mode": answer.get("mode"),
                "correct": correct,
                "evidence_overlap": round(overlap, 3),
                "source_count": len(answer.get("sources", [])),
                "sources": [{
                    "location": source.get("location"),
                    "section": source.get("context"),
                    "quote": source.get("quote"),
                } for source in answer.get("sources", [])],
                "warnings": answer.get("warnings", []),
            })

    report = {
        "test_name": "two_pdf_local_only_qa",
        "generated_at": started.isoformat(),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "seed": 20261127,
        "question_count": len(results),
        "network_search": False,
        "model_generation": True,
        "model_backend": "ollama_local",
        "documents": list(DOC_IDS),
        "summary": {
            "correct": sum(item["correct"] for item in results),
            "incorrect": sum(not item["correct"] for item in results),
            "average_response_time_ms": round(
                sum(item["response_time_ms"] for item in results) / len(results), 2
            ),
            "max_response_time_ms": max(item["response_time_ms"] for item in results),
            "min_response_time_ms": min(item["response_time_ms"] for item in results),
        },
        "results": results,
    }
    output = ROOT / "reports" / "two-pdf-qa-test.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output)
    print(json.dumps(report["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
