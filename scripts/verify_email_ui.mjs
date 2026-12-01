// Optional macOS visual verification. Starts an isolated headless Chrome profile;
// never attaches to the user's browser, accounts, or cookies.
import {spawn} from 'node:child_process';
import {mkdtemp,readFile,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
const [reportFolder,outputFolder]=process.argv.slice(2);
if(!reportFolder||!outputFolder)throw new Error('Usage: node scripts/verify_email_ui.mjs report-folder output-folder');
const profile=await mkdtemp(path.join(tmpdir(),'ashare-isolated-preview-'));
const browser=spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',[
  '--headless=new','--disable-gpu','--no-first-run','--disable-background-networking',
  '--disable-sync','--remote-debugging-port=0',`--user-data-dir=${profile}`,'about:blank'
],{stdio:'ignore'});
let ws;
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
try{
  let port;
  for(let attempt=0;attempt<100;attempt++){
    try{port=Number((await readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0]);break;}catch{await pause(50);}
  }
  if(!port)throw new Error('Isolated Chrome did not start');
  const pages=await(await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  ws=new WebSocket(pages.find(page=>page.type==='page').webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true});});
  let id=0;const pending=new Map();
  ws.addEventListener('message',event=>{const msg=JSON.parse(event.data);const handler=pending.get(msg.id);if(handler){pending.delete(msg.id);msg.error?handler.reject(new Error(msg.error.message)):handler.resolve(msg.result);}});
  const call=(method,params={})=>new Promise((resolve,reject)=>{const key=++id;pending.set(key,{resolve,reject});ws.send(JSON.stringify({id:key,method,params}));});
  await call('Page.enable');
  const results=[];
  for(const target of [{name:'desktop',width:1200,height:1050,file:'A.html'},{name:'mobile',width:390,height:844,file:'B.html'}]){
    await call('Emulation.setDeviceMetricsOverride',{width:target.width,height:target.height,deviceScaleFactor:1,mobile:target.name==='mobile'});
    await call('Page.navigate',{url:pathToFileURL(path.resolve(reportFolder,target.file)).href});
    await pause(150);
    const measured=await call('Runtime.evaluate',{expression:'({viewport:innerWidth,scroll:document.documentElement.scrollWidth,title:document.title})',returnByValue:true});
    const measure=measured.result.value;
    if(measure.scroll>measure.viewport)throw new Error(`${target.name}: horizontal overflow ${measure.scroll}>${measure.viewport}`);
    const image=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
    await writeFile(path.join(outputFolder,`email-${target.name}.png`),Buffer.from(image.data,'base64'));
    results.push({...target,...measure,horizontalOverflow:false});
  }
  await writeFile(path.join(outputFolder,'email-layout-check.json'),JSON.stringify(results,null,2));
  console.log(JSON.stringify(results,null,2));
}finally{if(ws)ws.close();browser.kill('SIGTERM');}
