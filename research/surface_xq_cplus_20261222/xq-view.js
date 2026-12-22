"use strict";
// XQ thresholds applied to individual saved fills. The original signal snapshot is preserved.
const fixedFlowSnapshot=flowSnapshot;
function xqActive(){
 return $("xqMode").value==="xq"&&$("viewMode").value==="now"&&day>="2026-12-22";
}
flowSnapshot=function(index,cut,summaryOnly=false){
 const v=fixedFlowSnapshot(index,cut,summaryOnly);
 if(summaryOnly ? !($("xqMode").value==="xq"&&day>="2026-12-22") : !xqActive())return v;
 if(summaryOnly){
  const a=summaries.get(examples[index]?.code)?.summary?.xq;
  return {...v,latestPrice:numberOrNull(a?.price??summaries.get(examples[index]?.code)?.summary?.price),big:money(a?.large),small:money(a?.small),provisional:true,
          largeTrend:null,smallTrend:null,complete:false};
 }
 const x=detailData.get(examples[index]?.code)?.series?.xq_v1;
 const byMinute=new Map(x?.status==="OBSERVED_FILL"?(x.points||[]):[]);
 const points=v.points.map((p,i)=>{
  const a=byMinute.get(i);
  if(!a)return null;
  const value=(group,field)=>money(a?.[group]?.[field]);
  return {...(p||{}),price:numberOrNull(a.price),shares:["small","medium","large","extra"].reduce((n,g)=>n+(a[g]?.[3]||0),0),big:value("large",0),small:value("small",0),
    cumB:value("large",1),cumS:value("small",1),cumM:value("medium",1),cumX:value("extra",1)};
 });
 const tail=points.filter(Boolean).at(-1);
 return {...v,points,latestPrice:tail?.price??null,known:points.filter(Boolean).length,latest:points.findLastIndex(Boolean),asof:x?.known_at,big:tail?.cumB??null,small:tail?.cumS??null,provisional:true,
   complete:false,largeTrend:null,smallTrend:null};
};
const renderDetailBeforeXq=renderDetail;
renderDetail=function(){
 const signal=$("viewMode").value==="signal",eligible=day>="2026-12-22";
 $("xqMode").disabled=signal||!eligible;
 const active=xqActive();
 $("xqOverlayLegend").hidden=!active;
 $("xqMini").hidden=!active;
 $("xqExpanded").hidden=!active;
 $("xqNote").textContent=signal?"辨識時點沿用當時保存的固定金額快照。":
  !eligible?"此交易日使用既有固定金額分類。":
  active?"依 XQ 開盤價門檻逐筆分類。方向依成交報價判定，未知方向保留缺口。無委託編號，無法合併同一委託的分次成交。":
  "固定金額研究對照。";
 renderDetailBeforeXq();
};
$("xqMode").addEventListener("change",()=>{hoverIndex=null;renderDetail()});
renderList();
if(!$("detail").hidden)renderDetail();


$("xqExpanded").addEventListener("toggle",()=>{if($("xqExpanded").open)requestAnimationFrame(drawCharts)});

