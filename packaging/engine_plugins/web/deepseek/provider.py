"""DeepSeek official Search/Fetch; $0.75 per 1000 successful requests.

Official limits: Search 100 QPS, Fetch 25 QPS. Calls are serial per provider;
no fallback to another vendor. HTTP transport is the existing JARVIS search module.
"""
import time
from agent.web_search_provider import WebSearchProvider, get_provider_env
try:
    from . import jarvis_search as shared_search  # deployed from packaging/search.py
except ImportError:
    import search as shared_search

class DeepSeekWebProvider(WebSearchProvider):
    name = "deepseek"
    display_name = "DeepSeek Official"
    def supports_extract(self): return True
    def is_available(self):
        return bool(self._key())
    def _key(self):
        return get_provider_env("DEEPSEEK_SEARCH_KEY")
    def search(self, query, limit=5):
        try:
            key=self._key()
            if not key: raise ValueError("dedicated_search_key_missing")
            body=shared_search._ds_request(shared_search._DS_SEARCH_URL,{"query":query,"count":min(max(1,limit),50)},key)
            rows=body if isinstance(body,list) else body.get("results") or body.get("data") or []
            if isinstance(rows,dict): rows=rows.get("results") or rows.get("web") or []
            web=[{"title":str(r.get("title") or ""),"url":str(r.get("url") or ""),
                  "description":str(r.get("snippet") or r.get("content") or ""),"position":i+1,
                  "success":True,"status_code":200} for i,r in enumerate(rows[:limit]) if isinstance(r,dict)]
            return {"success":bool(web),"data":{"web":web},"status_code":200}
        except Exception as exc:
            return {"success":False,"error":"DeepSeek search failed: "+type(exc).__name__}
    def extract(self, urls, **kwargs):
        rows=[]
        for url in urls:
            try:
                key=self._key()
                if not key: raise ValueError("dedicated_search_key_missing")
                options={k:kwargs[k] for k in ("timeout","max_response_bytes") if k in kwargs}
                reply=shared_search.fetch_official_receipt(url,key,**options)
                status,body=reply.get("http_status"),reply.get("body")
                success=shared_search._ds_fetch_success(status,body)
                content=body.get("content", "") if isinstance(body,dict) else ""
                content=content if isinstance(content,str) else ""
                rows.append({"url":url,"title":str(body.get("title") or "") if isinstance(body,dict) else "","content":content,
                             "raw_content":content,"success":success,"status_code":status,
                             "error":None if success else "fetch_protocol_failed_or_unrecognized"})
            except Exception as exc:
                rows.append({"url":url,"content":"","success":False,"error":"DeepSeek fetch failed: "+type(exc).__name__})
        return rows
