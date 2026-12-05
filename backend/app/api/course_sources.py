"""Authenticated, source-bound original course files; never accept arbitrary paths."""

import hashlib
import html
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse

from app.api.dependencies import CurrentUser
from app.core.async_work import complete_in_thread
from app.services.course_materials import visible_materials

router = APIRouter(prefix="/api/v1/course-sources")
ROOT = Path(__file__).resolve().parents[3] / "data/course_materials"


def source_file(index, source: str, page: int):
    if Path(source).name != source or "\\" in source:
        raise HTTPException(404, "课件不存在")
    refs = [
        ref
        for parent in index.resolver.parents.values()
        if parent["source"] == source
        for ref in parent["source_refs"]
    ]
    hashes = {ref["source_sha256"] for ref in refs if ref.get("source_sha256")}
    if not refs or page not in {ref["page"] for ref in refs} or len(hashes) != 1:
        raise HTTPException(404, "未找到此引用的课件原页")
    path = ROOT / source
    if (
        not path.is_file()
        or path.is_symlink()
        or hashlib.sha256(path.read_bytes()).hexdigest() not in hashes
    ):
        raise HTTPException(409, "课件原文件缺失或版本不符")
    return path


async def checked(request, user, source, page):
    retrieval = getattr(request.app.state, "course_retrieval", None)
    if retrieval is None:
        raise HTTPException(503, "课件暂不可用")

    def resolve():
        grants = visible_materials(request.app.state.runtime.session_factory, int(user.user_id))
        if (source, retrieval.index.source_versions.get(source)) not in grants:
            raise HTTPException(404, "课件不存在")
        return source_file(retrieval.index, source, page)

    return await complete_in_thread(resolve)


@router.get("/file")
async def original(request: Request, user: CurrentUser, source: str, page: int = Query(ge=1)):
    path = await checked(request, user, source, page)
    return FileResponse(
        path,
        media_type="application/pdf"
        if path.suffix.lower() == ".pdf"
        else "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=path.name,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/view", response_class=HTMLResponse)
async def view(request: Request, user: CurrentUser, source: str, page: int = Query(ge=1)):
    path = await checked(request, user, source, page)
    title = html.escape(f"{source} · 第 {page} 页")
    url = f"/api/v1/course-sources/file?source={quote(source, safe='')}&amp;page={page}#page={page}"
    body = (
        f'<iframe title="{title}" src="{url}"></iframe>'
        if path.suffix.lower() == ".pdf"
        else f"<p>此来源是 PowerPoint 幻灯片，浏览器暂无原页预览。请下载原文件后查看第 {page} 页。</p>"
    )
    return HTMLResponse(
        f'''<!doctype html><html lang="zh"><meta charset="utf-8"><title>{title}</title>
<style>body{{margin:0;font:16px system-ui}}header{{padding:12px;background:#f3f5f8}}iframe{{width:100%;height:calc(100vh - 65px);border:0}}a{{margin-left:20px}}p{{padding:20px}}</style>
<header>{title}<a href="{url}" target="_blank" rel="noopener">打开原文件</a></header>{body}</html>''',
        headers={"Cache-Control": "private, no-store"},
    )
