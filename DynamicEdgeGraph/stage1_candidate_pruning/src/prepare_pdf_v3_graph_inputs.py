#!/usr/bin/env python3
"""Adapt the immutable PDF V3 canonical nodes to existing Stage-1 views."""
from __future__ import annotations
import argparse, hashlib, json
from collections import Counter
from pathlib import Path

def sha(path):
 h=hashlib.sha256()
 with path.open('rb') as f:
  for b in iter(lambda:f.read(1<<20),b''):h.update(b)
 return h.hexdigest()
def rows(path):
 with path.open(encoding='utf-8') as f:
  for line in f:
   if line.strip():yield json.loads(line)
def write(path,data):
 path.parent.mkdir(parents=True,exist_ok=True)
 tmp=path.with_suffix(path.suffix+'.tmp')
 with tmp.open('w',encoding='utf-8') as f:
  for row in data:f.write(json.dumps(row,ensure_ascii=False,sort_keys=True)+'\n')
 tmp.replace(path)
def main():
 p=argparse.ArgumentParser();p.add_argument('--canonical',type=Path,required=True);p.add_argument('--qa',type=Path,required=True);p.add_argument('--out',type=Path,required=True);a=p.parse_args()
 nodes=list(rows(a.canonical));ids=[x['canonical_node_id'] for x in nodes]
 if len(ids)!=len(set(ids)):raise ValueError('duplicate canonical IDs')
 views=[];empty=0
 for x in nodes:
  text=str(x.get('content_text') or '').strip()
  if not text:
   empty+=1;text=f"{x['node_type']} node on page {x['page_number']} of {x.get('document_title') or x['document_id']}"
  prefix={'TABLE':'Table','CAPTION':'Caption','VISUAL':'Visual','COMPOSITE':'Composite'}.get(x['node_type'],'Text')
  views.append({'view_id':x['canonical_node_id']+'::pdf_v3_content_v1','node_id':x['canonical_node_id'],'document_id':x['document_id'],'page_number':x['page_number'],'node_type':x['node_type'],'modality':x['modality'],'view_kind':'pdf_v3_content_v1','retrieval_text':prefix+': '+text})
 write(a.out/'retrieval_views.jsonl',views)
 qa=list(rows(a.qa));write(a.out/'query_views.jsonl',({'view_id':r['draft_id']+'::query_v1','node_id':r['draft_id'],'document_id':'QUERY','page_number':0,'node_type':'QUERY','modality':'QUERY','view_kind':'query_v1','retrieval_text':r['question']} for r in qa))
 manifest={'canonical_path':str(a.canonical.resolve()),'canonical_sha256':sha(a.canonical),'canonical_nodes':len(nodes),'modalities':dict(Counter(x['modality'] for x in nodes)),'node_types':dict(Counter(x['node_type'] for x in nodes)),'documents':len({x['document_id'] for x in nodes}),'pages':len({(x['document_id'],x['page_number']) for x in nodes}),'retrieval_views':len(views),'empty_content_metadata_views':empty,'qa_path':str(a.qa.resolve()),'qa_sha256':sha(a.qa),'query_views':len(qa),'gold_or_query_used_for_graph_construction':False,'query_view_policy':'question-only; stored separately and never consumed by candidate-discovery routes; used after graph freeze for evaluation and existing training-state candidate counting','policy':'candidate retrieval_views use only canonical content and document/page/type metadata; no topic, query, answer, target or gold fields'}
 (a.out/'input_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
 print(json.dumps(manifest,ensure_ascii=False))
if __name__=='__main__':main()
