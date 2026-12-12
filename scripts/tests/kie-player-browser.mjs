/** Actual Chrome + official AppBridge; real MCP create handler with simulated provider, no KIE network. */
import {createRequire} from 'node:module';
import fs from 'node:fs/promises';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
const require=createRequire(path.join(process.env.KIE_PLAYER_NODE_MODULES,'../package.json'));
const {build}=require('esbuild');const {chromium}=require('playwright');
const [base,output]=process.argv.slice(2);
await fs.mkdir(output,{recursive:true});
const hostCode=`
import {AppBridge,PostMessageTransport} from '@modelcontextprotocol/ext-apps/app-bridge';
let serial=0;const scenario=new URLSearchParams(location.search).get('scenario')||'success';window.proof={polls:0,errors:[],calls:[],scenario};
async function rpc(method,params){const r=await fetch('/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({jsonrpc:'2.0',id:++serial,method,params})});const body=await r.json();if(body.error)throw Error(JSON.stringify(body.error));return body.result;}
try {
 await rpc('initialize',{protocolVersion:'2025-03-26',capabilities:{},clientInfo:{name:'official-appbridge-video-proof',version:'1'}});
 const tools=await rpc('tools/list',{});const create=tools.tools.find(t=>t.name==='create_video');
 if(create._meta.ui.visibility.join()!=='model')throw Error('Creation must not be callable by the UI');
 const resource=(await rpc('resources/read',{uri:create._meta.ui.resourceUri})).contents[0];
 const bridge=new AppBridge(null,{name:'Official MCP Apps AppBridge Host',version:'2.0.4'},{serverTools:{},openLinks:{}},{hostContext:{theme:'dark'}});
 const iframe=document.querySelector('iframe');
 bridge.onsizechange=({height,width})=>{if(height)iframe.style.height=Math.ceil(height)+'px';if(width){window.proof.requestedWidth=width;iframe.style.width=Math.min(width,document.body.clientWidth)+'px';}};
 window.addEventListener('resize',()=>{if(window.proof.requestedWidth)iframe.style.width=Math.min(window.proof.requestedWidth,document.body.clientWidth)+'px';});
 bridge.oncalltool=async params=>{window.proof.calls.push(params.name);if(!['get_video_task','report_video_playback'].includes(params.name))throw Error('Only status/observation permitted');if(params.name==='get_video_task')window.proof.polls++;const result=await rpc('tools/call',params);if(params.name==='get_video_task')try{window.proof.lastTaskData=result.structuredContent||JSON.parse(result.content[0].text);}catch{}return result;};
 bridge.onerror=e=>window.proof.errors.push(String(e));
 bridge.oninitialized=async()=>{
  window.proof.initialized=true;window.bridge=bridge;
  const args={request_key:'browser-create-'+scenario,prompt:scenario+' browser fixture, no real KIE request',model:'kling-2.6/text-to-video',duration_seconds:scenario==='validation'?99:5,aspect_ratio:'1:1',sound:false};
  await bridge.sendToolInput({arguments:args});
  window.proof.calls.push('create_video');
  const created=await rpc('tools/call',{name:'create_video',arguments:args});
  window.proof.creationReturned=true;
  await bridge.sendToolResult(created);
 };
 await bridge.connect(new PostMessageTransport(iframe.contentWindow,iframe.contentWindow));
 const domains=resource._meta.ui.csp.resourceDomains.join(' ');
 const csp='<meta http-equiv="Content-Security-Policy" content="default-src \\'none\\'; script-src \\'unsafe-inline\\'; style-src \\'unsafe-inline\\'; media-src '+domains+'; connect-src \\'none\\'">';
 iframe.srcdoc=resource.text.replace('<head>','<head>'+csp);
} catch(e){window.proof.errors.push(String(e));}
`;
await build({stdin:{contents:hostCode,resolveDir:path.dirname(process.env.KIE_PLAYER_NODE_MODULES)},bundle:true,format:'esm',outfile:path.join(output,'host.js')});
await fs.writeFile(path.join(output,'host.html'),'<!doctype html><meta charset="utf-8"><title>MCP Apps 视频交付验证</title><style>body{background:#171717;color:#eee;font:16px system-ui;margin:24px;max-width:850px}iframe{width:100%;max-width:100%;height:760px;border:1px solid #ddd;border-radius:12px}</style><h2>MCP Apps · 视频预览与归档恢复</h2><p>官方 AppBridge / 只读工具刷新 / 已生成视频</p><iframe sandbox="allow-scripts allow-same-origin allow-popups" title="KIE video MCP App"></iframe><script type="module" src="/host.js"></script>');
async function verifyLayouts(page,frame){
 const layouts=[];
 for(const [name,width,height] of [['square',960,960],['landscape',1280,720],['portrait',720,1280]]){
  const fixture=path.join(output,'layout-'+name+'.mp4');
  const generated=spawnSync('ffmpeg',['-v','error','-f','lavfi','-i',`color=c=slategray:s=${width}x${height}:r=10`,'-t','2','-an','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart','-y',fixture],{encoding:'utf8'});
  if(generated.status!==0)throw Error(generated.stderr);
  let release;const gate=new Promise(resolve=>{release=resolve;});
  const url='https://tempfile.aiquickdraw.com/layout-fixture-'+name+'.mp4';
  await page.route(url,async route=>{await gate;await route.fulfill({path:fixture,contentType:'video/mp4'});});
  await page.evaluate(args=>window.bridge.sendToolInput({arguments:args}),{request_key:'layout-preview-'+name,aspect_ratio:width+':'+height});
  await page.evaluate(async url=>window.bridge.sendToolResult({content:[{type:'text',text:JSON.stringify({task_id:'layout-fixture',state:'success',storage_state:'stored',video_urls:[url]})}]}),url);
  await frame.locator('#placeholder').waitFor({state:'visible'});
  if(!await frame.locator('video').evaluate(v=>v.hidden))throw Error('Player visible before frame decoded');
  const placeholderBox=await frame.locator('#stage').boundingBox();
  if(placeholderBox.height<100)throw Error('Placeholder collapsed into an empty toolbar');
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  await frame.locator('#stage').screenshot({path:path.join(output,'placeholder-'+name+'.png')});
  release();
  await frame.locator('#placeholder').waitFor({state:'hidden'});
  const geometry=await frame.locator('video').evaluate(v=>({width:v.videoWidth,height:v.videoHeight,objectFit:getComputedStyle(v).objectFit}));
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  const box=await frame.locator('#stage').boundingBox();
  if((await frame.locator('body').innerText()).trim())throw Error('Card contains extra text');
  if(geometry.width!==width||geometry.height!==height||Math.abs(box.width/box.height-width/height)>.01||box.height>428||box.width>428||geometry.objectFit!=='contain')throw Error('Incorrect proportional preview '+JSON.stringify({name,geometry,box}));
  const expected={square:[240,240],landscape:[240*16/9,240],portrait:[240,240*16/9]}[name];
  if(Math.abs(box.width-expected[0])>1||Math.abs(box.height-expected[1])>1)throw Error('Incorrect compact dimensions '+name);
  await page.setViewportSize({width:360,height:900});
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  const mobileBox=await frame.locator('#stage').boundingBox();
  if(mobileBox.x+mobileBox.width>360||Math.abs(mobileBox.width/mobileBox.height-width/height)>.01)throw Error('Mobile preview overflow '+JSON.stringify({name,mobileBox}));
  await page.setViewportSize({width:1000,height:1040});
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  await frame.locator('#stage').screenshot({path:path.join(output,'layout-'+name+'.png')});
  await page.evaluate(()=>window.bridge.sendToolResult({content:[{type:'text',text:JSON.stringify({task_id:'layout-fixture',state:'fail',video_urls:[],failure:{provider_message:'test failure'},recovery:{total_credits:null}})}]}));
  await frame.locator('#failure-icon').waitFor({state:'visible'});
  const failedBox=await frame.locator('#stage').boundingBox();
  if(Math.abs(failedBox.width-box.width)>1||Math.abs(failedBox.height-box.height)>1||(await frame.locator('body').innerText()).trim())throw Error('Failure card changed geometry or showed extra details');
  await frame.locator('#stage').screenshot({path:path.join(output,'failure-'+name+'.png')});
  await page.evaluate(()=>window.bridge.sendHostContextChange({containerDimensions:{maxWidth:160,maxHeight:128}}));
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  const constrainedBox=await frame.locator('#stage').boundingBox();
  const constrainedBody=await frame.locator('body').boundingBox();
  if(constrainedBody.width>161||constrainedBody.height>129||Math.abs(constrainedBox.width/constrainedBox.height-width/height)>.02)throw Error('Host container constraints ignored '+JSON.stringify({constrainedBox,constrainedBody}));
  await page.evaluate(()=>window.bridge.sendHostContextChange({containerDimensions:{maxWidth:1000,maxHeight:1000}}));
  await frame.locator('#stage').evaluate(el=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  layouts.push({name,geometry,box,mobileBox,failedBox,constrainedBox,constrainedBody});
 }
 return layouts;
}
if(base==='build')process.exit(0);
const browser=await chromium.launch({channel:'chrome',headless:true});
try{
 const page=await browser.newPage({viewport:{width:1000,height:1040}});
 const errors=[];page.on('pageerror',e=>errors.push(String(e)));
 await page.goto(base);
 await page.waitForFunction(()=>window.proof?.initialized&&window.bridge,{timeout:20000});
 const initialFrame=page.frameLocator('iframe');
 if(await initialFrame.locator('html').evaluate(el=>el.style.colorScheme)!=='dark')throw Error('Host theme not applied');
 await initialFrame.locator('#placeholder').waitFor({state:'visible'});
 if(!await initialFrame.locator('video').evaluate(v=>v.hidden))throw Error('Empty player controls shown before media exists');
 await page.screenshot({path:path.join(output,'loading-placeholder.png'),fullPage:true});
 if(await page.evaluate(()=>window.proof.creationReturned))throw Error('Placeholder was not displayed during creation');
 if(process.env.KIE_PLAYER_LAYOUT_ONLY==='1'){
  await page.waitForFunction(()=>window.proof.creationReturned,{timeout:20000});
  const layouts=await verifyLayouts(page,initialFrame);
  const backend=await(await page.request.get(base+'/info')).json();
  const result={status:'passed',mode:'layout_only',layouts,backend,host:'Official MCP Apps AppBridge + actual Chrome'};
  await fs.writeFile(path.join(output,'layout-result.json'),JSON.stringify(result,null,2));
  await fs.writeFile(path.join(output,'result.json'),JSON.stringify(result,null,2));
  console.log(JSON.stringify(result));await browser.close();process.exit(0);
 }

 const frame=page.frameLocator('iframe');
 try{await frame.locator('#stage[data-state=ready]').waitFor({state:'visible',timeout:45000});}catch(e){
  await page.screenshot({path:path.join(output,'failed-preview.png'),fullPage:true});
  const diagnostics=await frame.locator('video').evaluate(v=>({src:v.src,readyState:v.readyState,error:v.error&&v.error.message}));
  throw Error(String(e)+' '+JSON.stringify(diagnostics));
 }
 await frame.locator('video').evaluate(video=>new Promise((resolve,reject)=>{if(video.readyState>=1)return resolve();video.addEventListener('loadedmetadata',resolve,{once:true});setTimeout(()=>reject(Error('metadata timeout')),15000);}));
 const preview=await frame.locator('video').evaluate(v=>({width:v.videoWidth,height:v.videoHeight,src:v.currentSrc,duration:v.duration}));
 if(!preview.src.startsWith('https://tempfile.aiquickdraw.com/')||preview.width!==960||preview.height!==960)throw Error('Preview did not decode original media: '+JSON.stringify(preview));
 await frame.locator('video').evaluate(v=>new Promise((resolve,reject)=>{v.addEventListener('seeked',resolve,{once:true});v.currentTime=1.25;setTimeout(()=>reject(Error('seek timeout')),10000);}));
 await frame.locator('video').evaluate(v=>v.play());
 await frame.locator('video').evaluate(v=>new Promise((resolve,reject)=>{const check=()=>{if(v.currentTime>1.5){v.removeEventListener('timeupdate',check);resolve();}};v.addEventListener('timeupdate',check);check();setTimeout(()=>reject(Error('Video did not advance while playing')),10000);}));
 await frame.locator('video').evaluate(v=>v.pause());
 const position=await frame.locator('video').evaluate(v=>v.currentTime);
 await page.screenshot({path:path.join(output,'preview.png'),fullPage:true});
 let previewObservation;
 async function readObservation(){
  const info=await(await page.request.get(base+'/info')).json();
  const response=await page.request.post(base+'/rpc',{data:{jsonrpc:'2.0',id:991,method:'tools/call',params:{name:'get_video_playback',arguments:{task_id:info.local_task_id}}}});
  const result=(await response.json()).result;if(result.isError)throw Error(JSON.stringify(result));
  return result.structuredContent||JSON.parse(result.content[0].text);
 }
 if(process.env.KIE_PLAYER_REQUIRE_OBSERVATIONS==='1'){
  for(let i=0;i<40;i++){previewObservation=await readObservation();if(previewObservation.original.status==='preview_loaded')break;await page.waitForTimeout(100);}
  if(previewObservation.original.status!=='preview_loaded'||previewObservation.original.current_src!==preview.src)throw Error('Preview client report missing '+JSON.stringify(previewObservation));
 }
 await page.request.post(base+'/preview-decoded');
 await page.waitForFunction(()=>window.proof.lastTaskData?.archive_recovery?.alert?.active,{timeout:20000});
 await page.screenshot({path:path.join(output,'archive-alert.png'),fullPage:true});
 await page.waitForFunction(()=>window.proof.lastTaskData?.storage_state==='stored',{timeout:30000});
 await frame.locator('#stage[data-state=ready]').waitFor({state:'visible',timeout:20000});
 await page.waitForTimeout(1000);
 const saved=await frame.locator('video').evaluate(v=>({width:v.videoWidth,height:v.videoHeight,src:v.currentSrc,position:v.currentTime,paused:v.paused,readyState:v.readyState}));
 if(!saved.src.startsWith('https://cdn.everydayai.com.cn/')||saved.width!==960||Math.abs(saved.position-position)>.25)throw Error('Saved URL/playback position not preserved: '+JSON.stringify(saved));
 let savedObservation;
 if(process.env.KIE_PLAYER_REQUIRE_OBSERVATIONS==='1'){
  for(let i=0;i<40;i++){savedObservation=await readObservation();if(savedObservation.original.status==='permanent_loaded')break;await page.waitForTimeout(100);}
  if(savedObservation.original.status!=='permanent_loaded'||!savedObservation.original.permanent_switch_observed||savedObservation.original.current_src!==saved.src||savedObservation.original_player_id!==previewObservation.original_player_id)throw Error('Same original player did not report archived decode '+JSON.stringify(savedObservation));
 }
 await page.screenshot({path:path.join(output,'saved.png'),fullPage:true});
 const backend=await(await page.request.get(base+'/info')).json();const host=await page.evaluate(()=>window.proof);
 if(backend.provider_posts!==1||backend.actual_kie_network_requests!==0||backend.provider_gets!==1||backend.archive_attempts!==4||host.errors.length||errors.length)throw Error(JSON.stringify({backend,host,errors}));
 const polls=host.polls;
 await page.waitForTimeout(6000);
 if(await page.evaluate(()=>window.proof.polls)!==polls)throw Error('Polling did not stop after stored');
 if(host.calls.filter(n=>n==='create_video').length!==1||host.calls.includes('show_video'))throw Error('User should not need another display call');
 const failurePage=await browser.newPage({viewport:{width:1000,height:1040}});
 await failurePage.goto(base+'/?scenario=failure');
 await failurePage.waitForFunction(()=>window.proof?.initialized&&window.bridge,{timeout:20000});
 const failureFrame=failurePage.frameLocator('iframe');
 await failureFrame.locator('#placeholder').waitFor({state:'visible'});
 await failurePage.screenshot({path:path.join(output,'create-placeholder.png'),fullPage:true});
 await failureFrame.locator('#failure-icon').waitFor({state:'visible',timeout:20000});
 const failureData=await failurePage.evaluate(()=>window.proof.lastTaskData);
 const reason=failureData.failure.provider_message;
 if(!reason.includes('Content policy rejected')||failureData.recovery.total_credits!==0)throw Error('Failure metadata missing');
 if((await failureFrame.locator('body').innerText()).trim())throw Error('Failure card should show only broken image icon');
 if(!await failureFrame.locator('video').evaluate(v=>v.hidden)||await failureFrame.locator('#stage').getAttribute('aria-busy')!=='false')throw Error('Failure still displays loading/empty player');
 await failurePage.screenshot({path:path.join(output,'generation-failed.png'),fullPage:true});
 const failureHost=await failurePage.evaluate(()=>window.proof);
 await failurePage.waitForTimeout(6000);
 if(await failurePage.evaluate(()=>window.proof.polls)!==failureHost.polls)throw Error('Failure polling continued');
 const failureBackend=await(await failurePage.request.get(base+'/info?scenario=failure')).json();
 if(failureBackend.provider_posts!==1||failureBackend.actual_kie_network_requests!==0||failureBackend.archive_attempts!==0||failureBackend.state!=='fail')throw Error('Failure retried creation '+JSON.stringify(failureBackend));
 const failureProof={host:failureHost,backend:failureBackend,reason};
 await failurePage.close();
 const rejectedPage=await browser.newPage();await rejectedPage.goto(base+'/?scenario=validation');
 const rejectedFrame=rejectedPage.frameLocator('iframe');
 await rejectedFrame.locator('#failure-icon').waitFor({state:'visible',timeout:20000});
 const rejectedReason=await rejectedFrame.locator('#stage').getAttribute('aria-label');
 if((await rejectedFrame.locator('body').innerText()).trim())throw Error('Rejected card should show only broken image icon');
 if(!rejectedReason||!await rejectedFrame.locator('video').evaluate(v=>v.hidden)||await rejectedFrame.locator('#stage').getAttribute('aria-busy')!=='false')throw Error('Creation rejection left a loading player');
 const rejectedHost=await rejectedPage.evaluate(()=>window.proof);
 const rejectedBackend=await(await rejectedPage.request.get(base+'/info?scenario=validation')).json();
 if(rejectedHost.polls!==0||rejectedBackend.provider_posts!==0||rejectedHost.calls.filter(n=>n==='create_video').length!==1)throw Error('Rejected creation was resubmitted');
 await rejectedPage.screenshot({path:path.join(output,'creation-rejected.png'),fullPage:true});
 const rejectedProof={host:rejectedHost,backend:rejectedBackend,reason:rejectedReason};await rejectedPage.close();
 const layouts=await verifyLayouts(page,frame);
 const result={status:'passed',previewObservation,savedObservation,preview_playback_position:position,host:'Official MCP Apps AppBridge 2.0.4 + actual Chrome iframe',preview,saved,layouts,backend,failureProof,rejectedProof,hostProof:host,errors};
 await fs.writeFile(path.join(output,'result.json'),JSON.stringify(result,null,2));console.log(JSON.stringify(result));
}finally{await browser.close();}
