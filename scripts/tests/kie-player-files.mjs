/** Actual Chrome + official MCP Apps bridge. Local file operations are contract fixtures;
 * native clipboard/download are exercised separately against existing user media. */
import {createRequire} from 'node:module';
import fs from 'node:fs/promises';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
const require=createRequire(path.join(process.env.KIE_PLAYER_NODE_MODULES,'../package.json'));
const {build}=require('esbuild'),{chromium}=require('playwright');
const output=process.argv[2];await fs.mkdir(output,{recursive:true});
const fixture=path.join(output,'fixture.mp4');
const made=spawnSync('ffmpeg',['-v','error','-f','lavfi','-i','color=c=slategray:s=960x960:r=10','-t','2','-an','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart','-y',fixture],{encoding:'utf8'});
if(made.status)throw Error(made.stderr);
const url='https://cdn.everydayai.com.cn/personal/7aaf08f8/videos/generated/agent/file-actions.mp4';
const local='91ad863d-9889-4c99-9125-7d645ae2c03a';
const html=(await fs.readFile(new URL('../../backend/services/kie_mcp_player.html',import.meta.url),'utf8')).replace('__PLAYER_MEDIA_ORIGINS__',JSON.stringify(['https://cdn.everydayai.com.cn','https://tempfile.aiquickdraw.com'])).replace('__PLAYER_WATCH_ORIGINS__','[]');
const browser=await chromium.launch({channel:'chrome',headless:true});const proofs=[];
try{
 for(const mode of ['local','host','unsupported','error']){
  const host=`import {AppBridge,PostMessageTransport} from '@modelcontextprotocol/ext-apps/app-bridge';
  const mode=${JSON.stringify(mode)},url=${JSON.stringify(url)},local=${JSON.stringify(local)};
  window.calls=[];window.downloadRequests=[];window.opened=0;window.open=()=>window.opened++;
  const data={local_task_id:local,task_id:'existing-provider',state:'success',storage_state:'stored',video_urls:[url]};
  const bridge=new AppBridge(null,{name:'File action contract host',version:'1'},{serverTools:{},...(mode==='host'?{downloadFile:{}}:{})},{hostContext:{theme:'dark'}});
  const iframe=document.querySelector('iframe');
  bridge.oncalltool=async params=>{window.calls.push(params);
   let value;
   if(params.name==='get_video_task')value=data;
   else if(params.name==='prepare_video_download')value={url,filename:'product-video.mp4',resource:{type:'resource_link',uri:url,name:'product-video.mp4',mimeType:'video/mp4'}};
   else if(params.name==='download_video_file')value={downloaded:true,source:'owned_cdn'};
   else if(params.name==='copy_video_file')value={copied_file:true,copied_link:false};
   else throw Error('Unexpected tool: '+params.name);
   if(mode==='error'&&params.name==='copy_video_file')return {isError:true,content:[{type:'text',text:'Injected clipboard denial'}]};
   return {content:[{type:'text',text:JSON.stringify(value)}]};};
  bridge.ondownloadfile=async params=>{window.downloadRequests.push(params);return {};};
  bridge.oninitialized=async()=>{window.bridge=bridge;
   await bridge.sendToolInput({arguments:{request_key:'existing-file-actions',aspect_ratio:'1:1'}});
   await bridge.sendToolResult({content:[{type:'text',text:JSON.stringify(data)}],_meta:{...(mode==='local'||mode==='error'?{'kie/local-file-actions':{tools:['copy_video_file','download_video_file']}}:{})}});
  };
  await bridge.connect(new PostMessageTransport(iframe.contentWindow,iframe.contentWindow));
  window.hostReady=true;`;
  const bundled=await build({stdin:{contents:host,resolveDir:path.dirname(process.env.KIE_PLAYER_NODE_MODULES)},bundle:true,format:'esm',write:false});
  const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(String(e)));
  await page.route(url,r=>r.fulfill({path:fixture,contentType:'video/mp4',headers:{'Content-Disposition':'attachment; filename="product-video.mp4"'}}));
  await page.setContent('<iframe sandbox="allow-scripts allow-same-origin" style="width:240px;height:240px"></iframe>');
  await page.addScriptTag({type:'module',content:bundled.outputFiles[0].text});
  await page.waitForFunction(()=>window.hostReady);
  await page.locator('iframe').evaluate((el,html)=>el.srcdoc=html,html);
  const frame=page.frameLocator('iframe');await frame.locator('#stage[data-state=ready]').waitFor({timeout:15000});
  await frame.locator('#stage').hover();
  if(mode==='unsupported'){
   if(!await frame.locator('#copy-video').isDisabled()||!await frame.locator('#download-video').isDisabled())throw Error('Unsupported file action must not pretend to work');
  }else if(mode==='error'){
   await frame.locator('#copy-video').click();await frame.locator('#file-feedback').filter({hasText:'文件操作未完成'}).waitFor();
   if(await frame.locator('#file-feedback').textContent()==='视频文件已复制，可粘贴到微信／企微')throw Error('Clipboard failure claimed success');
  }else{
   if(mode==='host'&&!await frame.locator('#copy-video').isDisabled())throw Error('Remote host cannot claim file clipboard');
   await frame.locator('#download-video').click();
   await frame.locator('#file-feedback').filter({hasText:mode==='host'?'已交给客户端下载':'已保存到下载目录'}).waitFor();
   if(mode==='local'){
    await frame.locator('#copy-video').click();await frame.locator('#file-feedback').filter({hasText:'视频文件已复制'}).waitFor();
   }
  }
  const result=await page.evaluate(()=>({calls:window.calls,downloads:window.downloadRequests,opened:window.opened}));
  if(result.opened||errors.length||result.calls.some(c=>c.name==='create_video'))throw Error('Page navigation, errors or generation '+JSON.stringify({result,errors}));
  if(mode==='host'&&(result.downloads.length!==1||result.downloads[0].contents[0].uri!==url))throw Error('Host download did not use CDN resource');
  if(mode==='local'&&result.calls.filter(c=>['copy_video_file','download_video_file'].includes(c.name)).length!==2)throw Error('Local bridge actions missing');
  await frame.locator('#stage').screenshot({path:path.join(output,mode+'.png')});proofs.push({mode,...result,errors});await page.close();
 }
 const proof={status:'passed',actual_generation_calls:0,proofs};await fs.writeFile(path.join(output,'result.json'),JSON.stringify(proof,null,2));console.log(JSON.stringify(proof));
}finally{await browser.close();}
