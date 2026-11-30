// Exercise the actual browser page using a simulated video stream and the
// actual pinned OCR engine. No real webcam or live deployment is claimed.
const {chromium}=require('playwright');
const assert=require('assert');
const fs=require('fs'),http=require('http'),path=require('path');
const ROOT=path.resolve(__dirname,'..');
let reads=0,acks=0,crosses=0,auth=null,ackAt=0,readsBefore=0;
const summary=()=>({available:crosses?13:14,occupied:crosses?21:20,vehiclesInside:crosses?21:20});
const gate=()=>({lane:'entrance',authorization:auth,barrier:auth&&auth.status==='acknowledged'?'open':'closed',canAck:auth?.status==='pending',canCross:auth?.status==='acknowledged',authorizationHistory:auth?[auth]:[]});
const server=http.createServer(async(req,res)=>{
 const url=new URL(req.url,'http://localhost');
 const file={'/gate':'cloud_gate.html','/browser-ocr-frame':'browser_ocr_frame.html','/browser-gate.js':'browser_gate.js'}[url.pathname];
 if(file){res.writeHead(200,{'Content-Type':file.endsWith('.js')?'application/javascript':'text/html; charset=utf-8'});return res.end(fs.readFileSync(path.join(ROOT,file)))}
 let raw='';for await(const chunk of req)raw+=chunk;
 const body=raw?JSON.parse(raw):{};let result,status=200;
 if(url.pathname==='/api/auth/login')result={token:'mock-admin-session'};
 else if(url.pathname==='/api/public/summary')result=summary();
 else if(url.pathname.startsWith('/api/browser-gate/')&&req.headers.authorization!=='Bearer mock-admin-session'){status=403;result={error:'Auth required'}}
 else if(url.pathname==='/api/browser-gate/state')result=gate();
 else if(url.pathname==='/api/browser-gate/read'){
  reads++;assert.equal(body.plate,'ABC1234');assert(body.confidence>=.75);assert.equal(body.lane,'entrance');
  if(!auth){auth={id:'auth-1',requestId:body.eventId,decision:'approved',status:'pending',plate:body.plate,bay:'S-11',commandId:'cmd-1',visitId:'visit-1'};result={ok:true,authorizationId:auth.id,bay:'S-11'}}
  else result={ok:false,reason:'ACTIVE_VISIT_EXISTS',detail:'Already inside',authorizationId:'denial-1'};
 }else if(url.pathname==='/api/browser-gate/ack'){acks++;ackAt=Date.now();auth.status='acknowledged';result={ok:true}}
 else if(url.pathname==='/api/browser-gate/cross'){crosses++;assert(Date.now()-ackAt>=4900);assert.equal(body.authorizationId,auth.id);auth.status='crossed';result={ok:true}}
 else if(url.pathname==='/api/auth/logout')result={ok:true};
 else {status=404;result={error:'Not found'}}
 res.writeHead(status,{'Content-Type':'application/json'});res.end(JSON.stringify(result));
});
(async()=>{
 await new Promise(r=>server.listen(0,'127.0.0.1',r));
 const browser=await chromium.launch({headless:true,args:['--no-sandbox']});
 try{
  const context=await browser.newContext();
  // Use exact npm package bytes rather than depending on live CDN availability.
  await context.route('https://cdn.jsdelivr.net/npm/**',async route=>{
   const pathname=new URL(route.request().url()).pathname;
   const mappings=[['/npm/tesseract.js@5.1.1/','node_modules/tesseract.js/'],['/npm/tesseract.js-core@5.1.1/','node_modules/tesseract.js-core/'],['/npm/@tesseract.js-data/eng@1.0.0/','node_modules/@tesseract.js-data/eng/']];
   const match=mappings.find(([prefix])=>pathname.startsWith(prefix));
   if(!match)return route.abort();
   const suffix=pathname.slice(match[0].length);
   const target=path.join(ROOT,match[1],suffix);
   if(!fs.existsSync(target)||!fs.statSync(target).isFile())return route.abort();
   await route.fulfill({status:200,headers:{'access-control-allow-origin':'*','content-type':suffix.endsWith('.js')?'application/javascript':suffix.endsWith('.wasm')?'application/wasm':'application/octet-stream'},body:fs.readFileSync(target)});
  });
  await context.addInitScript(()=>{
   if(window!==window.top)return;
   window.mockSpoken=[];
   Object.defineProperty(window,'speechSynthesis',{configurable:true,value:{cancel(){},speak(u){window.mockSpoken.push(u.text)}}});
   window.SpeechSynthesisUtterance=class{constructor(text){this.text=text}};
   Object.defineProperty(navigator.mediaDevices,'getUserMedia',{configurable:true,value:async()=>{
    const canvas=document.createElement('canvas');canvas.width=1280;canvas.height=720;
    const ctx=canvas.getContext('2d');window.mockPlate='ABC1234';
    const draw=()=>{ctx.fillStyle='white';ctx.fillRect(0,0,1280,720);ctx.fillStyle='black';ctx.font='bold 145px Arial';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText(window.mockPlate,640,360)};
    draw();setInterval(draw,100);return canvas.captureStream(10);
   }});
  });
  const page=await context.newPage();
  page.on('pageerror',e=>console.log('page error',e.message));
  page.on('console',m=>{if(m.type()==='error')console.log('console',m.text().slice(0,300))});
  await page.goto('http://127.0.0.1:'+server.address().port+'/gate');
  await page.locator('#password').fill('mock-password');
  await page.locator('#signIn button').click();
  await page.locator('#start').click();
  try{await page.waitForFunction(()=>document.querySelector('#crossing').textContent.includes('Simulated crossing confirmed'),{},{timeout:110000})}
  catch(e){console.log('camera',await page.locator('#cameraStatus').innerText(),'error',await page.locator('#error').innerText(),'decision',await page.locator('#decision').innerText());throw e}
  assert.equal(reads,1);assert.equal(acks,1);assert.equal(crosses,1);
  assert.equal(await page.locator('#bay').innerText(),'Assigned slot: S-11');
  await page.waitForTimeout(3500);
  assert.equal(reads,1,'Continuously visible plate must not create a second request');
  const speech=await page.evaluate(()=>window.mockSpoken);
  assert.equal(speech.filter(x=>x.includes('Please proceed to parking slot S 11')).length,1);
  await page.locator('#stop').click();
  assert.equal(await page.locator('#cameraStatus').innerText(),'Camera stopped');
  console.log('PASS V11 browser Gate: real OCR on synthetic frames, authorization, crossing delay, speech and continuous plate deduplication');
 }finally{await browser.close();server.close()}
})().catch(e=>{console.error(e);server.close();process.exitCode=1});
