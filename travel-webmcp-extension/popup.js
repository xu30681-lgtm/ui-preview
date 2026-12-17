const out=document.getElementById("out");
const API="https://travel-task.xuhomenas.top", TOKEN="__TOKEN__";
async function call(tool,args){const[tab]=await chrome.tabs.query({active:true,currentWindow:true});return chrome.tabs.sendMessage(tab.id,{type:"travel-tool-call",tool,args});}
document.getElementById("check").onclick=async()=>{out.textContent="执行中…";try{out.textContent=JSON.stringify(await call("travel-check-page",{}),null,1).slice(0,1500);}catch(e){out.textContent="失败："+e.message;}};
document.getElementById("fill").onclick=async()=>{out.textContent="拉取云端任务…";try{const t=await(await fetch(API+"/task",{headers:{"X-Token":TOKEN}})).json();if(!t.tool){out.textContent="云端暂无任务";return;}const r=await call(t.tool,t.args||{});out.textContent=JSON.stringify(r,null,1).slice(0,1500);await fetch(API+"/result",{method:"POST",headers:{"X-Token":TOKEN,"Content-Type":"application/json"},body:JSON.stringify(r)});}catch(e){out.textContent="失败："+e.message;}};
