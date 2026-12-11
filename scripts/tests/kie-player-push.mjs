/** Player regression: push, polling fallback, same-URL recovery; never calls generation. */
import {createRequire} from 'node:module';
import fs from 'node:fs/promises';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
const require=createRequire(path.join(process.env.KIE_PLAYER_NODE_MODULES,'../package.json'));
const {chromium}=require('playwright');
const output=process.argv[2];await fs.mkdir(output,{recursive:true});
const html=(await fs.readFile(new URL('../../backend/services/kie_mcp_player.html',import.meta.url),'utf8'))
 .replace('__PLAYER_MEDIA_ORIGINS__',JSON.stringify(['https://cdn.everydayai.com.cn','https://tempfile.aiquickdraw.com']))
 .replace('__PLAYER_WATCH_ORIGINS__',JSON.stringify(['https://example.com']));
const fixture=path.join(output,'fixture.mp4');
const made=spawnSync('ffmpeg',['-v','error','-f','lavfi','-i','color=c=slategray:s=960x960:r=10','-t','2','-an','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart','-y',fixture],{encoding:'utf8'});
if(made.status)throw Error(made.stderr);
const local='00000000-0000-4000-8000-000000000001',url='https://cdn.everydayai.com.cn/personal/test/recovery.mp4';
const waiting={local_task_id:local,task_id:'vendor-existing',state:'waiting',storage_state:'pending',video_urls:[],updated_at:'2026-12-12T01:00:00.000Z'};
const success={...waiting,state:'success',storage_state:'stored',video_urls:[url],updated_at:'2026-12-12T01:00:02.000Z'};
const watch={url:'https://example.com/api/kie-mcp-watch/'+local,token:'test-task-scoped-capability'};
const browser=await chromium.launch({channel:'chrome',headless:true});const proofs=[];
try{
 for(const mode of ['push-and-media-recovery','polling-fallback','terminal-failure']){
  const page=await browser.newPage({viewport:{width:800,height:700}});let mediaLoads=0,watchRequests=0;const errors=[];page.on('pageerror',e=>errors.push(String(e)));
  await page.route(url,async route=>{mediaLoads++;if(mode==='push-and-media-recovery'&&mediaLoads===1)return route.abort('failed');await route.fulfill({path:fixture,contentType:'video/mp4'});});
  await page.route(watch.url,async route=>{
   watchRequests++;if(route.request().postData()!==watch.token)throw Error('Capability body missing');
   if(mode==='polling-fallback')return route.abort('failed');
   const data=mode==='terminal-failure'?{...waiting,state:'fail',updated_at:success.updated_at}:success;
   await route.fulfill({contentType:'text/event-stream',headers:{'Access-Control-Allow-Origin':'*'},body:'event: status\ndata: '+JSON.stringify(data)+'\n\n'});
  });
  await page.setContent('<iframe style="border:0;width:240px;height:240px"></iframe>');
  await page.evaluate(success=>{
   window.statusQueries=0;
   window.addEventListener('message',event=>{
    const m=event.data;
    if(m.method==='ui/initialize')event.source.postMessage({jsonrpc:'2.0',id:1,result:{protocolVersion:'2026-01-26',hostContext:{theme:'dark'}}},'*');
    if(m.method==='tools/call'){
     if(m.params.name!=='get_video_task')throw Error('Player attempted non-read-only call');
     window.statusQueries++;event.source.postMessage({jsonrpc:'2.0',id:m.id,result:{content:[{type:'text',text:JSON.stringify(success)}]}},'*');
    }
   });
  },success);
  await page.locator('iframe').evaluate((el,html)=>el.srcdoc=html,html);
  const frame=page.frameLocator('iframe');await frame.locator('#status').filter({hasText:'等待视频结果'}).waitFor({state:'attached'});
  const send=data=>page.evaluate(data=>document.querySelector('iframe').contentWindow.postMessage({jsonrpc:'2.0',method:'ui/notifications/tool-result',params:data},'*'),data);
  await page.evaluate(()=>document.querySelector('iframe').contentWindow.postMessage({jsonrpc:'2.0',method:'ui/notifications/tool-input',params:{arguments:{request_key:'readonly-regression',aspect_ratio:'1:1'}}},'*'));
  const initial=await frame.locator('#stage').boundingBox();await frame.locator('#stage').evaluate(el=>el.dataset.proofIdentity='original-frame');
  await frame.locator('#placeholder').waitFor({state:'visible'});
  await send({content:[{type:'text',text:JSON.stringify(waiting)}],_meta:{'kie/task-watch':watch}});
  if(mode==='terminal-failure'){
   await frame.locator('#stage[data-state=error]').waitFor();
   if(mediaLoads)throw Error('Failure tried loading video');
  }else{
   try{await frame.locator('#stage[data-state=ready]').waitFor({timeout:15000});}catch(error){throw Error(JSON.stringify({mode,mediaLoads,watchRequests,queries:await page.evaluate(()=>window.statusQueries),state:await frame.locator('#stage').getAttribute('data-state'),detail:await frame.locator('#detail').textContent(),video:await frame.locator('video').evaluate(v=>({src:v.src,ready:v.readyState,error:v.error?.message})),errors})+' '+error);}
   const size=await frame.locator('video').evaluate(v=>({width:v.videoWidth,height:v.videoHeight}));
   if(size.width!==960||size.height!==960)throw Error('Incorrect geometry');
   await frame.locator('video').evaluate(v=>v.play());
   await page.waitForTimeout(500);
   if(!await frame.locator('video').evaluate(v=>v.currentTime>.1))throw Error('Video did not advance');
   // A delayed old query must never regress a newer push to "waiting".
   await send({content:[{type:'text',text:JSON.stringify(waiting)}]});
   if(await frame.locator('#stage').getAttribute('data-state')!=='ready')throw Error('Stale state regressed UI');
  }
  const queries=await page.evaluate(()=>window.statusQueries),box=await frame.locator('#stage').boundingBox();
  if(mode==='push-and-media-recovery'&&(queries!==0||mediaLoads!==2))throw Error('Push/reload did not recover independently of polling');
  if(mode==='polling-fallback'&&queries<1)throw Error('Polling did not recover push outage');
  if(await frame.locator('#stage').getAttribute('data-proof-identity')!=='original-frame'||Math.abs(box.width-initial.width)>1||Math.abs(box.height-initial.height)>1||errors.length)throw Error('Frame replaced or errors occurred');
  await frame.locator('#stage').screenshot({path:path.join(output,mode+'.png')});
  proofs.push({mode,queries,watchRequests,mediaLoads,initial,box,errors});await page.close();
 }
 await fs.writeFile(path.join(output,'result.json'),JSON.stringify({status:'passed',proofs,paid_calls:0},null,2));console.log(JSON.stringify({status:'passed',proofs,paid_calls:0}));
}finally{await browser.close();}
