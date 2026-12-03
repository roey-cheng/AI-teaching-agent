"use strict";

const hashToken = new URLSearchParams(location.hash.slice(1)).get("token");
const token = hashToken || sessionStorage.getItem("course-review-token") || "";
if (hashToken) sessionStorage.setItem("course-review-token", hashToken);
const launchDocument = new URLSearchParams(location.search).get("doc");
const launchPage = Number(new URLSearchParams(location.search).get("page") || 0);
history.replaceState(null, "", location.pathname + location.search);

const W = ReviewWorkflow;
const $ = selector => document.querySelector(selector);
const state = {index:null, queue:[], page:null, currentKey:null, loading:0, saving:false, focused:null, drafts:new Map(), supported:false};
const categoryLabels = {scan:"扫描候选",empty:"缺少文字 / 空表格",visibility:"可见性问题",layout:"组合布局",vision:"图片内容",excluded:"隐藏页 / 备注",decoration:"重复装饰",no_rule_flags:"未触发检查规则"};
const kindLabels = {text:"文字",title:"标题",code:"代码",table:"表格",image:"图片",drawing:"绘图对象",group:"组合对象",speaker_notes:"演讲备注"};
const actionLabels = {use:"内容正确，保留",exclude:"不需要这部分",needs_work:"内容有问题，待补充",unsure:"暂不确定，待复核",ocr:"补识别图片文字（旧 OCR 意向）",vision:"解释这张图（旧视觉理解意向）",full_page:"结合整页解释（旧整页理解意向）"};
const sourceLabels = {element:"此内容的决定",asset:"沿用同图决定",page:"沿用旧整页意向"};
const problemActions = new Set(["needs_work","unsure","ocr","vision","full_page"]);
const suspiciousRoutes = new Set(["visibility_review","structure_review","image_review","excluded_by_default"]);
const reasonLabels = {
  image_content_not_yet_understood:"这张图片尚未转换成可检索的文字说明。",
  little_native_text_large_image_could_be_scan_or_diagram:"提取出的文字很少，页面主要是图片，需要对照原页。",
  empty_table_text_requires_review:"检测到了表格区域，但单元格文字没有提取出来。",
  native_text_not_retained_review_page:"PDF 有文字层，但当前解析结果没有保留这些文字。",
  native_images_not_retained_as_pictures_review_page:"PDF 中的部分图片未进入原解析结果。",
  native_image_supplement_not_retained_by_docling:"这是从 PDF 补出的原始图片，需要核对是否完整。",
  original_stream_appearance_requires_review:"原始图片可能缺少页面上的裁剪、遮罩或组合效果。",
  potential_standalone_image_confirm_before_api_call:"这可能是一张独立图片，请确认图和标注是否完整。",
  repeated_small_image_possible_decoration_not_discarded:"多页出现的小图片，可能是校徽或装饰。",
  text_from_document_not_ocr:"文字直接来自文件，尚未执行 OCR。",
  image_overlaps_text_or_shares_group:"图片和文字重叠或属于同一组，需要结合原页核对。",
  native_drawing_or_unsupported_object:"包含绘图对象，当前结果可能没有完整保留其含义。",
  native_lines_or_freeforms_may_connect_content:"线条可能连接不同内容，请核对箭头和对应关系。",
  possible_page_number:"这段内容可能是页码。",
  white_text_visibility_uncertain:"检测到白色文字，需要核对原页是否实际可见。",
  outside_page_bounds:"部分内容位于页面边界之外。",
  isolated_symbol_in_shape:"图形中有孤立字符，可能是残留内容。",
  cropped_image_original_contains_unshown_regions:"原图含有在课件中被裁掉的区域。",
  rotated_shape_geometry_requires_review:"内容经过旋转，需要核对阅读顺序与位置。",
  hidden_shape:"这是被隐藏的对象。",hidden_slide:"这是隐藏页。",
  speaker_notes:"这是演讲备注，默认不用于学生检索。",
  no_extracted_elements_not_proof_of_blank_page:"当前没有提取结果，不代表原页为空白。"
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function button(text, action, className="") {
  const node = el("button",className,text); node.type="button";
  node.addEventListener("click",() => { if (!state.saving) Promise.resolve().then(action).catch(showError); });
  return node;
}
async function api(path, options={}) {
  const response = await fetch(path,{...options,headers:{"X-Review-Token":token,"Content-Type":"application/json",...(options.headers||{})}});
  if (!response.ok) {
    if (response.status===403) throw new Error("访问链接已失效，请使用服务启动时提供的完整链接。尚未保存此次操作。");
    if (response.status===503) throw new Error("保存未成功，已留在当前页。请检查服务后再试。");
    throw new Error(`请求未完成（${response.status}），没有跳过当前页。`);
  }
  return response.json();
}
function toast(text,error=false) {
  $("#toast").textContent=text; $("#toast").className=error?"show error":"show";
  clearTimeout(toast.timer); toast.timer=setTimeout(()=>{$("#toast").className="";},6000);
}
function showError(error) { toast(error.message||"操作未完成，已保留当前页面。",true); }
function imageUrl(path) { return `${path}${path.includes("?")?"&":"?"}token=${encodeURIComponent(token)}`; }
function draftKey(id) { return `${state.currentKey}/${id}`; }
function draft(id, fallback="") { return state.drafts.has(draftKey(id))?state.drafts.get(draftKey(id)):fallback; }
function setBusy(busy) {
  state.saving=busy;
  document.querySelectorAll("button,select,input,textarea").forEach(node=>{node.disabled=busy;});
  if (!busy) updateControls();
}
function filters() { return {status:$("#review-filter").value,high:$("#high").checked,category:$("#category").value}; }
function rebuildQueue() {
  state.queue=W.queue(state.index,filters());
  const select=$("#page-picker"); select.replaceChildren();
  for (const item of state.queue) {
    const mark=item.page.review?.complete?(item.page.review.needs_follow_up?"已核对·待补处理":"已核对"):"待核对";
    const option=el("option","",`${item.doc.source} · 第 ${item.page.number} 页 · ${mark}`);
    option.value=W.key(item); select.append(option);
  }
  if (state.currentKey && !state.queue.some(item=>W.key(item)===state.currentKey) && state.page) {
    const option=el("option","",`${state.page.source} · 第 ${state.page.number} 页（当前筛选外）`);
    option.value=state.currentKey; select.append(option);
  }
  if (state.currentKey) select.value=state.currentKey;
  $("#queue-count").textContent=`${state.queue.length} 页`;
  const counts=W.totals(state.index);
  const progress=$("#progress"); progress.replaceChildren();
  progress.append(el("strong","",`${counts.checked} / ${counts.pages}`),document.createTextNode(" 页已核对"),el("br"),document.createTextNode(`${counts.followUp} 页待补处理 · ${state.index.decision_count||0} 项决定已保存`));
  updateControls();
}
function updateControls() {
  const position=state.queue.findIndex(item=>W.key(item)===state.currentKey);
  $("#previous").disabled=state.saving||position<=0;
  $("#next").disabled=state.saving||(!state.queue.length)||position>=state.queue.length-1;
  $("#complete").disabled=state.saving||!state.page||!state.supported;
  $("#reopen").disabled=state.saving||!state.supported;
  $("#zoom").disabled=!state.page;
  if (!state.supported) document.querySelectorAll(".actions button,.small-actions button,#reset-legacy").forEach(node=>{node.disabled=true;});
}
async function loadPage(docId,number) {
  const request=++state.loading;
  const page=await api(`/api/document/${encodeURIComponent(docId)}?page=${number}`);
  if (request!==state.loading) return;
  state.page=page; state.currentKey=`${docId}/p${number}`; state.focused=null;
  const url=new URL(location.href);url.searchParams.set("doc",docId);url.searchParams.set("page",number);
  history.replaceState(null,"",url.pathname+url.search);
  rebuildQueue(); renderPage();
}
async function selectKey(key) {
  const item=state.queue.find(item=>W.key(item)===key);
  if (item) await loadPage(item.doc.id,item.page.number);
}
function clearPage() {
  ++state.loading; state.page=null; state.currentKey=null;
  const url=new URL(location.href);url.searchParams.delete("doc");url.searchParams.delete("page");
  history.replaceState(null,"",url.pathname+url.search);
  rebuildQueue(); $("#page-picker").selectedIndex=-1;
  $("#page-title").textContent="当前范围没有待核对页面";
  $("#page-meta").textContent="可以在筛选中查看“已核对，待补处理”或“全部页面”。";
  $("#page-status").textContent=""; $("#elements").replaceChildren();
  $("#preview").replaceChildren(el("p","empty-state","当前筛选已检查完毕。待补处理的内容仍会保留。"));
  $("#extracted-text").replaceChildren(); $("#text-count").textContent="";
  $("#element-count").textContent=""; $("#routing-reasons").replaceChildren();
  $("#legacy-panel").hidden=true; $("#reopen").hidden=true;
  $("#review-note").value=""; $("#preview-note").textContent=""; $("#issue-count").textContent="";
  $("#completion-title").textContent="核对进度已保存";
  $("#completion-help").textContent="审核完成不代表已执行补提取，也不代表资料已经发布。";
  updateControls();
}
function renderPage() {
  const page=state.page; if (!page) return;
  $("#page-title").textContent=`${page.source} · 第 ${page.number} 页`;
  $("#page-meta").textContent=page.categories.map(value=>categoryLabels[value]||value).join(" · ");
  $("#review-note").value=draft("page-note",page.review?.note||"");
  renderPreview(); renderText(); renderIssues(); renderLegacy(); renderElements(); renderCompletion(); updateControls();
}
function renderPreview() {
  const page=state.page,root=$("#preview"); root.className="preview"; root.replaceChildren();
  $("#zoom").textContent="放大原页";
  $("#source-heading").textContent=page.format==="pdf"?"① 对照课件原页":"① 对照 PPTX 结构预览";
  const wrapper=el("div",page.format==="pdf"?"page-image":"slide-structure");
  if (page.format==="pdf") {
    const img=el("img","pdf-page"); img.alt=`${page.source} 第 ${page.number} 页原页预览`; img.src=imageUrl(page.preview_url);
    img.addEventListener("error",()=>toast("原页预览未载入，请先确认原页后再判断内容。",true)); wrapper.append(img);
    $("#preview-note").textContent="这是原页画面；右侧才是已经提取出的内容。";
  } else {
    for (const item of page.elements) {
      if (item.kind==="speaker_notes"||!item.bbox) continue;
      const box=el("div",`slide-element kind-${item.kind}${suspiciousRoutes.has(item.route)?" suspicious":""}`);
      positionBox(box,item.bbox); box.title=item.id;
      if (item.asset_url) {const img=el("img");img.src=imageUrl(item.asset_url);img.alt=item.id;box.append(img);} else box.textContent=item.text||kindLabels[item.kind]||item.kind;
      wrapper.append(box);
    }
    $("#preview-note").textContent="根据原生坐标重建的结构，不是 PowerPoint 最终画面。可见性和复杂布局仍需对照原文件。";
  }
  const focused=page.elements.find(item=>item.id===state.focused);
  if (focused?.bbox) {const box=el("div","source-highlight");positionBox(box,focused.bbox);wrapper.append(box);}
  root.append(wrapper);
}
function positionBox(node,box) {
  const [left,top,right,bottom]=box;
  node.style.left=`${Math.max(0,left)*100}%`;node.style.top=`${Math.max(0,top)*100}%`;
  node.style.width=`${Math.max(.5,(Math.min(1,right)-Math.max(0,left))*100)}%`;
  node.style.height=`${Math.max(.5,(Math.min(1,bottom)-Math.max(0,top))*100)}%`;
}
function renderText() {
  const texts=state.page.elements.filter(item=>typeof item.text==="string"&&item.text.trim());
  $("#text-count").textContent=`${texts.length} 段`;
  const root=$("#extracted-text");root.replaceChildren();
  if (!texts.length) {
    const notice=el("div","notice");notice.append(el("strong","","当前没有提取出的文字"),el("p","","下方即使显示图片，也不代表图片里的字已被识别。请标记需要补充，不能据此认定提取完整。"));root.append(notice);return;
  }
  for (const item of texts) {
    root.append(el("div","text-origin",`${kindLabels[item.kind]||item.kind} · ${item.id}`),el("pre","text-block",item.text));
  }
}
function renderIssues() {
  const reasons=state.page.routing_reasons||[]; const root=$("#routing-reasons");root.replaceChildren();
  $("#issue-count").textContent=reasons.length?`（${reasons.length}）`:"";
  for (const reason of reasons) root.append(el("li","",reasonLabels[reason]||`待核对标记：${reason}`));
  if (!reasons.length) root.append(el("li","","没有命中检查规则，仍请对照原页确认提取结果。"));
}
function renderLegacy() {
  const decision=state.page.page_decision;$("#legacy-panel").hidden=!decision;
  const root=$("#legacy-content");root.replaceChildren();
  if (!decision) return;
  root.append(el("p","",actionLabels[decision.action]||decision.label||decision.action));
  if (decision.note) root.append(el("p","",`原备注：${decision.note}`));
  root.append(el("p","","原决定已保留。内容自己的决定优先，其次是同图决定，最后才沿用这条整页意向；不需要再选一次整页处理方式。"));
}
function suggestion(item) {
  if (item.kind==="table"&&!item.text) return "表格文字为空：先检查能否直接读取原生文字；必要时再补识字，并保留行列对应关系。";
  if ((item.reasons||[]).includes("white_text_visibility_uncertain")) return "请对照原页确认文字是否实际可见。";
  if (item.kind==="image") return "若图片中的文字或图意是教学内容，可以标记“需要补充”。这里尚未运行识字或看图模型。";
  return "有遗漏、错字或顺序问题时，标记“需要补充”并备注位置即可，不必替程序选择技术。";
}
function renderElements() {
  const page=state.page,root=$("#elements");root.replaceChildren();
  let shown=0;
  page.elements.forEach((item,index)=>{
    const individuallyDecided=["element","asset"].includes(item.effective_source)&&item.effective_decision;
    if ($("#pending-only").checked&&individuallyDecided) return;
    shown++;
    const effective=item.effective_decision||item.decision||item.asset_decision;
    const card=el("article",`element-card${individuallyDecided?" decided":""}${state.focused===item.id?" focused":""}`);
    const header=el("header");header.append(el("strong","",`${index+1}. ${kindLabels[item.kind]||item.kind}`));
    header.append(button("在原页定位",()=>{state.focused=item.id;renderPreview();document.querySelectorAll(".element-card").forEach(node=>node.classList.remove("focused"));card.classList.add("focused");},"locate"));
    card.append(header,el("div","element-id",item.id));
    if (item.text?.trim()) card.append(el("pre","",item.text));
    if (item.asset_url) {
      const img=el("img");img.src=imageUrl(item.asset_url);img.alt=`${item.id} 提取图片`;img.loading="lazy";card.append(img,el("p","image-caption","这是提取出的图片，不是 OCR 识别结果。"));
    } else if (!item.text?.trim()) card.append(el("p","element-placeholder",item.kind==="table"?"表格区域已找到，但单元格文字为空。":"当前没有可核对的文字或图片，请结合原页检查。"));
    if (effective) card.append(el("div",`decision-badge${problemActions.has(effective.action)?" pending":""}`,`${sourceLabels[item.effective_source]||"已保存"}：${actionLabels[effective.action]||effective.label||effective.action}`));
    if (item.decision&&item.asset_decision) card.append(el("p","old-decision",`同图原标记仍保留：${item.asset_decision.label}；此处以本内容的决定为准。`));
    if (item.asset_decision?.note) card.append(el("p","old-decision",`已保存的同图备注：${item.asset_decision.note}`));
    const note=el("textarea","element-note");note.maxLength=500;note.placeholder="可选：哪一部分有问题？";note.setAttribute("aria-label",`${item.id} 内容备注`);
    note.value=draft(item.id,item.decision?.note||"");note.addEventListener("input",()=>state.drafts.set(draftKey(item.id),note.value));
    const actions=el("div","actions");
    for (const [action,label] of [["use","内容正确"],["needs_work","需要补充"],["exclude","不需要"],["unsure","暂不确定"]]) {
      const node=button(label,()=>saveDecision(action,"element",item.id,note.value));node.dataset.action=action;
      if (effective?.action===action) node.classList.add("selected");actions.append(node);
    }
    card.append(actions);
    const details=el("details","advanced");details.append(el("summary","","备注与可选处理建议"),note,el("p","",suggestion(item)));
    const optional=el("div","small-actions");
    for (const [action,label] of [["ocr","补识别文字"],["vision","解释这张图"],["full_page","结合整页解释"]]) optional.append(button(label,()=>saveDecision(action,"element",item.id,note.value)));
    details.append(optional);
    if (item.decision) details.append(button("撤销此内容的决定",()=>saveDecision("reset","element",item.id,"")));
    if (item.asset?.sha256) {
      const assets=el("div","small-actions");
      assets.append(button(item.asset_decision?"撤销同图决定":"相同图片都不需要",()=>saveDecision(item.asset_decision?"reset":"exclude","asset",item.asset.sha256,note.value)));
      details.append(assets);
    }
    card.append(details);root.append(card);
  });
  $("#element-count").textContent=`显示 ${shown} / ${page.elements.length} 项内容${shown<page.elements.length?"；隐藏的内容仍计入整页进度。":"。"}`;
  if (!page.elements.length) root.append(el("p","notice","这一页没有提取到内容。可以保存为待补处理，不能自动当作空白页。"));
  else if (!shown) root.append(el("p","empty-state","逐项决定均已保存。取消“只看未确认内容”可检查和修改。"));
}
function renderCompletion() {
  const review=state.page.review||{};
  const remaining=review.remaining_elements||0;
  const pending=remaining>0||review.needs_follow_up;
  $("#page-status").textContent=review.complete?(review.needs_follow_up?"已核对 · 待补处理":"已核对"):`已确认 ${review.decided_elements||0} / ${review.total_elements||0} 项`;
  $("#page-status").className=`badge${pending?" pending":""}`;
  $("#reopen").hidden=!review.complete;
  $("#complete").textContent=review.complete?"继续下一页":pending?"保存待处理并下一页":"完成核对并下一页";
  $("#completion-title").textContent=review.complete?"本页核对进度已保存":`已逐项确认 ${review.decided_elements||0} / ${review.total_elements||0} 项内容`;
  $("#completion-help").textContent=pending?`还有${remaining}项未逐项确认${review.needs_follow_up?"，或存在需补充 / 复核的问题":""}。保存后保留在“待补处理”，不会视为提取合格，也不会运行模型。`:"全部内容逐项确认后可自动下一页。核对完成不代表已发布到知识库。";
  if (review.progress_stale&&!review.complete) $("#completion-help").textContent="课件、解析结果或决定已有变化，请重新核对本页。已有备注和决定仍保留。";
}
async function refreshAfterSave(origin,before,autoAdvance,message) {
  const [index,page]=await Promise.all([api("/api/index"),api(`/api/document/${origin.doc_id}?page=${origin.number}`)]);
  state.index=index;
  if (state.currentKey!==`${origin.doc_id}/p${origin.number}`) return;
  state.page=page;rebuildQueue();
  if (page.review?.complete&&page.review.completion_source==="elements") {
    const noteKey=`${state.currentKey}/page-note`;
    const saved=await api("/api/review",{method:"POST",body:JSON.stringify({doc_id:origin.doc_id,page:origin.number,action:"complete",note:state.drafts.get(noteKey)??page.review.note??"",acknowledge_pending:true})});
    page.review=saved.review;state.drafts.delete(noteKey);
  }
  if (autoAdvance&&page.review?.complete) {
    const next=W.nextKey(before,state.queue,state.currentKey,$("#review-filter").value==="pending");
    if (next) {await selectKey(next);window.scrollTo({top:0,behavior:"smooth"});}
    else {clearPage();}
    toast(`${message}；${page.review.needs_follow_up?"待补处理项已保留。":"本页已核对。"}`);
  } else {renderPage();toast(message);}
}
async function saveDecision(action,targetType,targetId,note) {
  if (state.saving||!state.supported||!state.page) return;
  const origin=state.page,before=[...state.queue];
  setBusy(true);
  try {
    await api("/api/decision",{method:"POST",body:JSON.stringify({doc_id:origin.doc_id,page:origin.number,target_type:targetType,target_id:targetId,action,note})});
    const auto=targetType!=="page"&&action!=="reset"&&$("#auto-next").checked;
    await refreshAfterSave(origin,before,auto,action==="reset"?"决定已撤销":"内容决定已保存");
  } finally {setBusy(false);}
}
async function completePage(reopen=false) {
  if (state.saving||!state.page||!state.supported) return;
  const origin=state.page,before=[...state.queue];
  setBusy(true);
  try {
    await api("/api/review",{method:"POST",body:JSON.stringify({doc_id:origin.doc_id,page:origin.number,action:reopen?"reopen":"complete",note:$("#review-note").value,acknowledge_pending:true})});
    state.drafts.delete(`${state.currentKey}/page-note`);
    await refreshAfterSave(origin,before,!reopen,reopen?"本页已重新打开核对":"本页核对进度已保存");
  } finally {setBusy(false);}
}
async function filterChanged() {
  if (!state.index||state.saving)return;
  rebuildQueue();
  if (state.queue.some(item=>W.key(item)===state.currentKey))return;
  if (state.queue.length)await selectKey(W.key(state.queue[0]));else clearPage();
}
async function start() {
  if (!token) throw new Error("缺少访问凭据，请用服务启动时提供的完整链接打开。不要仅复制端口地址。");
  state.index=await api("/api/index");state.supported=state.index.capabilities?.review_workflow===2;
  if (!state.supported) {$("#service-warning").hidden=false;$("#service-warning").textContent="当前服务尚未更新，不能保存新版核对进度。为保护已有决定，本页暂只读；请使用新版服务入口。";}
  rebuildQueue();
  if (launchDocument&&launchPage) await loadPage(launchDocument,launchPage);
  else if (state.queue.length)await selectKey(W.key(state.queue[0]));else clearPage();
}
$("#page-picker").addEventListener("change",event=>selectKey(event.target.value).catch(showError));
for(const id of ["review-filter","high","category"]) $("#"+id).addEventListener("change",()=>filterChanged().catch(showError));
$("#pending-only").addEventListener("change",()=>{if(state.page)renderElements();updateControls();});
$("#previous").addEventListener("click",()=>{const i=state.queue.findIndex(item=>W.key(item)===state.currentKey);if(i>0)selectKey(W.key(state.queue[i-1])).catch(showError);});
$("#next").addEventListener("click",()=>{const i=state.queue.findIndex(item=>W.key(item)===state.currentKey);if(i<state.queue.length-1)selectKey(W.key(state.queue[i+1])).catch(showError);});
$("#complete").addEventListener("click",()=>completePage().catch(showError));
$("#reopen").addEventListener("click",()=>completePage(true).catch(showError));
$("#reset-legacy").addEventListener("click",()=>saveDecision("reset","page","","").catch(showError));
$("#zoom").addEventListener("click",()=>{$("#preview").classList.toggle("zoomed");$("#zoom").textContent=$("#preview").classList.contains("zoomed")?"恢复大小":"放大原页";});
$("#review-note").addEventListener("input",event=>{if(state.page)state.drafts.set(draftKey("page-note"),event.target.value);});
document.addEventListener("keydown",event=>{if(state.saving||event.target.matches("input,textarea,select,button,summary"))return;if(event.key==="j")$("#next").click();if(event.key==="k")$("#previous").click();});
start().catch(error=>{$("#preview").textContent=error.message;showError(error);});
