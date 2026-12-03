// Exercise the actual browser page using a simulated video stream and the
// actual pinned OCR engine. No real webcam or live deployment is claimed.
const {chromium}=require('playwright');
const assert=require('assert');
const fs=require('fs'),http=require('http'),path=require('path');
const ROOT=path.resolve(__dirname,'..');
let reads=0,acks=0,crosses=0,auth=null,ackAt=0,readsBefore=0,firstReadAt=0;
const summary=()=>({available:crosses===1?13:14,occupied:crosses===1?21:20,vehiclesInside:crosses===1?21:20});
const gate=lane=>({lane,authorization:auth?.lane===lane?auth:null,barrier:auth&&auth.status==='acknowledged'?'open':'closed',canAck:auth?.status==='pending',canCross:auth?.status==='acknowledged',authorizationHistory:auth?[auth]:[]});
const server=http.createServer(async(req,res)=>{
 const url=new URL(req.url,'http://localhost');
 const file={'/gate':'cloud_gate.html','/browser-ocr-frame':'browser_ocr_frame.html','/browser-gate.js':'browser_gate.js','/parkpulse.css':'parkpulse.css'}[url.pathname];
 if(file){res.writeHead(200,{'Content-Type':file.endsWith('.js')?'application/javascript':file.endsWith('.css')?'text/css; charset=utf-8':'text/html; charset=utf-8'});return res.end(fs.readFileSync(path.join(ROOT,file)))}
 const mapping=[['/ocr-assets/v1/engine/','.ocr-assets/engine/'],['/ocr-assets/v1/core/','.ocr-assets/core/'],['/ocr-assets/v1/lang/','.ocr-assets/lang/']].find(([prefix])=>url.pathname.startsWith(prefix));
 if(mapping){const suffix=url.pathname.slice(mapping[0].length);const asset=path.join(ROOT,mapping[1],suffix);
  if(!fs.existsSync(asset)||!fs.statSync(asset).isFile()){res.writeHead(404);return res.end()}
  res.writeHead(200,{'Content-Type':suffix.endsWith('.js')?'application/javascript':suffix.endsWith('.wasm')?'application/wasm':'application/octet-stream'});return res.end(fs.readFileSync(asset))}

 let raw='';for await(const chunk of req)raw+=chunk;
 const body=raw?JSON.parse(raw):{};let result,status=200;
 if(url.pathname==='/api/auth/login')result={token:'mock-admin-session'};
 else if(url.pathname==='/api/public/summary')result=summary();
 else if(url.pathname.startsWith('/api/browser-gate/')&&!req.headers['x-parkpulse-kiosk']){status=403;result={error:'Auth required'}}
 else if(url.pathname==='/api/browser-gate/state')result=gate(url.searchParams.get('lane')||'entrance');
 else if(url.pathname==='/api/browser-gate/read'){
  reads++;if(!firstReadAt)firstReadAt=Date.now();assert.equal(body.plate,'ABC1234');assert(body.confidence>=.80);assert(body.confirmationScores.length===(body.confidence>=.85?2:3));assert.equal(body.lane,crosses===0?'entrance':'exit');
  if(!auth||(auth.status==='crossed'&&auth.lane==='entrance'&&body.lane==='exit')){auth={id:'auth-'+(crosses+1),lane:body.lane,requestId:body.eventId,decision:'approved',status:'pending',plate:body.plate,bay:'S-11',commandId:'cmd-'+(crosses+1),visitId:'visit-1'};result={ok:true,authorizationId:auth.id,bay:'S-11'}}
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
  // The browser must work without any third-party CDN access.
  await context.route('https://**/*',route=>route.abort());
  await context.addInitScript(()=>{
   if(window!==window.top)return;
   window.mockSpoken=[];
   Object.defineProperty(window,'speechSynthesis',{configurable:true,value:{cancel(){},speak(u){window.mockSpoken.push(u.text)}}});
   window.SpeechSynthesisUtterance=class{constructor(text){this.text=text}};
   Object.defineProperty(navigator.mediaDevices,'getUserMedia',{configurable:true,value:async()=>{
    const canvas=document.createElement('canvas');canvas.width=1280;canvas.height=720;
    const ctx=canvas.getContext('2d');window.mockPlate='ABC1234';
    const draw=()=>{ctx.fillStyle='#171717';ctx.fillRect(0,0,1280,720);ctx.fillStyle='#eeeeee';ctx.fillRect(260,255,760,210);ctx.fillStyle='#151515';ctx.font='bold 120px Arial';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText(window.mockPlate,640,360);ctx.beginPath();ctx.arc(295,385,5,0,Math.PI*2);ctx.fill()};
    draw();setInterval(draw,100);return canvas.captureStream(10);
   }});
  });
  const page=await context.newPage();
  page.on('pageerror',e=>console.log('page error',e.message));
  page.on('console',m=>{if(m.type()==='error')console.log('console',m.text().slice(0,300))});
  await page.goto('http://127.0.0.1:'+server.address().port+'/gate');
  assert.equal(await page.locator('#signIn').count(),0,'Gate must open without sign-in');
  assert.equal(await page.locator('html').getAttribute('data-ui-revision'),'13');
  assert.equal(await page.locator('.top .brand').innerText(),'MapúaParkPulse');
  assert.deepEqual(await page.locator('.hub-nav a').evaluateAll(links=>links.map(a=>a.getAttribute('href'))),['/','/student','/admin']);
  assert.equal(await page.locator('.footer').count(),1);
  assert(!(await page.locator('body').innerText()).includes('Classroom demonstration only'));
  for(const [width,height] of [[1280,850],[390,844]]){
   await page.setViewportSize({width,height});
   const layout=await page.evaluate(()=>{
    const a=document.querySelector('.camera-panel').getBoundingClientRect(),b=document.querySelector('.transaction-panel').getBoundingClientRect();
    return {overflow:document.documentElement.scrollWidth>innerWidth+1,cameraTop:a.top,cameraBottom:a.bottom,transactionTop:b.top,roi:document.querySelector('.roi').getBoundingClientRect().width};
   });
   assert(!layout.overflow,'Gate must not overflow at '+width);
   assert(layout.roi>100,'OCR frame must remain visible at '+width);
   assert(width>780?Math.abs(layout.cameraTop-layout.transactionTop)<2:layout.transactionTop>=layout.cameraBottom,'Gate cards must align or stack at '+width);
   await page.screenshot({path:'gate-v13-'+width+'-audit.png',fullPage:true});
  }
  await page.setViewportSize({width:1280,height:850});
  await page.screenshot({path:'hosted-gate-standard-capture.png',fullPage:true});
  await page.locator('.view-tab[data-kiosk-view="detailed"]').click();
  await page.screenshot({path:'hosted-gate-detailed-capture.png',fullPage:true});
  await page.locator('.view-tab[data-kiosk-view="standard"]').click();
  await page.locator('#start').click();
  const started=Date.now();
  try{await page.waitForFunction(()=>document.querySelector('#crossing').textContent.includes('Simulated crossing confirmed'),{},{timeout:110000})}
  catch(e){console.log('camera',await page.locator('#cameraStatus').innerText(),'error',await page.locator('#error').innerText(),'decision',await page.locator('#decision').innerText());throw e}
  console.log('Fast-scan synthetic camera start through first authorization: '+(firstReadAt-started)+' ms (includes model startup)');
  console.log('Fast-scan synthetic camera start through crossing: '+(Date.now()-started)+' ms (includes model startup and crossing delay)');
  assert.equal(reads,1);assert.equal(acks,1);assert.equal(crosses,1);
  assert.equal(await page.locator('#bay').innerText(),'Assigned slot: S-11');
  await page.screenshot({path:'gate-v13-active-audit.png',fullPage:true});
  await page.waitForTimeout(3500);
  assert.equal(reads,1,'Continuously visible plate must not create a second request');
  const speech=await page.evaluate(()=>window.mockSpoken);
  assert.equal(speech.filter(x=>x.includes('Please proceed to parking slot S 11')).length,1);
  await page.locator('#stop').click();
  assert.equal(await page.locator('#cameraStatus').innerText(),'Camera stopped');
  await page.locator('#lane').selectOption('exit');
  await page.locator('#start').click();
  await page.waitForFunction(()=>window.mockSpoken.some(x=>x.includes('Have a safe trip')),{},{timeout:110000});
  assert.equal(crosses,1,'Exit voice must precede the simulated exit crossing');
  await page.screenshot({path:'hosted-exit-approved-capture.png',fullPage:true});
  await page.waitForFunction(()=>document.querySelector('#crossing').textContent.includes('Simulated crossing confirmed'),{},{timeout:20000});
  assert.equal(crosses,2);
  await page.screenshot({path:'hosted-exit-completed-capture.png',fullPage:true});
  assert.equal(reads,2);
  assert.equal(acks,2);
  assert.equal(await page.evaluate(()=>window.mockSpoken.filter(x=>x.includes('Have a safe trip')).length),1);
  await page.locator('#stop').click();
  console.log('PASS V12 self-hosted browser Gate: real OCR on synthetic frames, authorization, crossing delay, speech and continuous plate deduplication');
 }finally{await browser.close();server.close()}
})().catch(e=>{console.error(e);server.close();process.exitCode=1});
