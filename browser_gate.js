'use strict';
const $=id=>document.getElementById(id);
let token=crypto.randomUUID();try{token=sessionStorage.getItem('parkpulse-kiosk-v12')||token;sessionStorage.setItem('parkpulse-kiosk-v12',token)}catch(_){}
let stream=null,running=false,starting=false,epoch=0,frameReady=false,ocrSeq=0,ocrPending=null,polling=false,submitting=false,owned=null,submitted=null,ackSeen=0,completed=false,crossing=false,candidate='',candidateCount=0,blankReads=0,latched=false,spoken=new Set();
const wait=ms=>new Promise(r=>setTimeout(r,ms));
function error(msg){$('error').textContent=msg||''}
async function api(path,body){
 const res=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json',...(path.startsWith('/api/browser-gate/')?{'X-ParkPulse-Kiosk':token}:{})},...(body===undefined?{}:{body:JSON.stringify(body)})});
 let result;try{result=await res.json()}catch(_){throw Error('Server unavailable')}
 if(!res.ok && !result.authorizationId){const e=Error(result.error||result.detail||('HTTP '+res.status));e.status=res.status;throw e;}
 return result;
}
function say(key,message){if(spoken.has(key))return;spoken.add(key);if(!$('audio').checked||!window.speechSynthesis)return;try{const speech=new SpeechSynthesisUtterance(message);speech.lang='en-PH';speech.volume=Number($('volume').value);speechSynthesis.cancel();speechSynthesis.speak(speech)}catch(_){}}
function resetPresence(){candidate='';candidateCount=0;blankReads=0;latched=false}
function stopCamera(){epoch++;running=false;starting=false;if(stream){stream.getTracks().forEach(t=>t.stop());stream=null}$('video').srcObject=null;$('start').disabled=false;$('stop').disabled=true;$('cameraStatus').textContent='Camera stopped';if(ocrPending){ocrPending.reject(Error('Camera stopped'));ocrPending=null}resetPresence()}
function ocr(op,image,timeout=90000){
 if(ocrPending)return Promise.reject(Error('OCR busy'));
 return new Promise((resolve,reject)=>{
  const id=++ocrSeq;const timer=setTimeout(()=>{if(ocrPending?.id===id)ocrPending=null;reject(Error('OCR timed out; restart camera or use backup'))},timeout);
  ocrPending={id,resolve:v=>{clearTimeout(timer);resolve(v)},reject:e=>{clearTimeout(timer);reject(e)}};
  $('ocrFrame').contentWindow.postMessage({id,op,image},location.origin);
 });
}
window.addEventListener('message',e=>{if(e.source!==$('ocrFrame').contentWindow||e.origin!==location.origin||!ocrPending||e.data?.id!==ocrPending.id)return;if(e.data.progress){if(starting)$('cameraStatus').textContent='OCR · '+e.data.progress+(Number.isFinite(e.data.percent)?' '+e.data.percent+'%':'');return}const pending=ocrPending;ocrPending=null;e.data.error?pending.reject(Error(e.data.error)):pending.resolve(e.data)});
async function prepareOcr(run){
 if(frameReady)return;
 const f=$('ocrFrame');
 await new Promise((resolve,reject)=>{const timer=setTimeout(()=>{f.onload=null;reject(Error('OCR frame failed to load'))},20000);f.onload=()=>{clearTimeout(timer);f.onload=null;resolve()};f.src='/browser-ocr-frame?attempt='+run+'-'+Date.now()});
 if(run!==epoch)throw Error('Camera stopped');
 await ocr('init',null,120000);if(run!==epoch)throw Error('Camera stopped');frameReady=true;
}
function capture(){
 const video=$('video'),canvas=$('crop');const sw=video.videoWidth,sh=video.videoHeight;if(!sw||!sh)return null;
 const x=Math.floor(sw*.08),y=Math.floor(sh*.23),cw=Math.floor(sw*.84),ch=Math.floor(sh*.54);
 canvas.width=Math.min(1000,Math.max(500,cw));canvas.height=Math.round(canvas.width*ch/cw);
 const ctx=canvas.getContext('2d');ctx.drawImage(video,x,y,cw,ch,0,0,canvas.width,canvas.height);
 const image=ctx.getImageData(0,0,canvas.width,canvas.height);for(let i=0;i<image.data.length;i+=4){const gray=.299*image.data[i]+.587*image.data[i+1]+.114*image.data[i+2];image.data[i]=image.data[i+1]=image.data[i+2]=gray}ctx.putImageData(image,0,0);return canvas.toDataURL('image/png');
}
function readPlate(result){
 const raw=String(result.text||'').toUpperCase().replace(/\s/g,'');
 const confidence=Number(result.confidence)/100;
 if(!raw){blankReads++;candidate='';candidateCount=0;if(blankReads>=3)latched=false;return null}
 blankReads=0;
 if(!/^[A-Z]{3}[0-9]{4}$/.test(raw)||!Number.isFinite(confidence)||confidence<.75){candidate='';candidateCount=0;return null}
 if(latched)return null;
 if(candidate===raw)candidateCount++;else{candidate=raw;candidateCount=1}
 return candidateCount>=2?{plate:raw,confidence}:null;
}
async function submit(read,run){
 if(submitting||owned||!running||run!==epoch)return;
 submitting=true;latched=true;$('lane').disabled=true;
 const body={...read,lane:$('lane').value,eventId:crypto.randomUUID(),observedAt:Date.now(),stickerId:$('sticker').value.trim()};submitted=body;
 try{
  let response;
  for(let n=0;n<3;n++){try{response=await api('/api/browser-gate/read',body);break}catch(e){if(n===2)throw e;await wait(500*(n+1))}}
  if(run!==epoch||!token)return;
  $('plate').textContent=body.plate;
  const id=response.authorizationId;
  if(response.ok&&id){owned=id;ackSeen=0;completed=false;$('decision').className='decision approved';$('decision').textContent='Access approved';$('bay').textContent='Parking slot: '+(response.bay||response.visit?.bay||'—');$('lane').disabled=true}
  else{$('decision').className='decision denied';$('decision').textContent='Access denied · '+(response.detail||response.display||response.reason||'Not authorized');$('bay').textContent='No new parking assignment';say(body.eventId,'Access denied. '+(response.detail||'Vehicle not authorized.'))}
 }catch(e){error(e.message+' — remove the plate before trying again.')}finally{submitting=false;if(!owned)$('lane').disabled=false}
}
async function recognitionLoop(run){
 while(running&&run===epoch&&token){
  if(owned||submitting){await wait(200);continue}
  try{
   const image=capture();if(!image){await wait(250);continue}
   const result=await ocr('read',image,25000);
   if(!running||run!==epoch)return;
   const read=readPlate(result);
   $('cameraStatus').textContent=latched?'Plate processed — remove it from view':read?'Plate confirmed: '+read.plate:result.text?.trim()?'Checking '+String(result.text).trim().slice(0,20)+' ('+Math.round(Number(result.confidence)||0)+'%)':'Scanning for a clear plate…';
   if(read)await submit(read,run);
  }catch(e){if(run!==epoch)return;frameReady=false;stopCamera();$('cameraStatus').textContent='OCR/camera failed — press Start camera to retry';error(e.message);return}
  await wait(250);
 }
}
async function startCamera(){
 if(starting||running||!token)return;
 starting=true;const run=++epoch;$('start').disabled=true;$('stop').disabled=false;error('');
 try{
  if(!navigator.mediaDevices?.getUserMedia)throw Error('HTTPS camera access is unavailable');
  const captureStream=await navigator.mediaDevices.getUserMedia({video:{width:{ideal:1280},height:{ideal:720},facingMode:{ideal:'environment'}},audio:false});
  if(run!==epoch){captureStream.getTracks().forEach(t=>t.stop());return}
  stream=captureStream;$('video').srcObject=stream;await $('video').play();
  if($('video').videoWidth&&$('video').videoHeight)$('video').parentElement.style.aspectRatio=$('video').videoWidth+'/'+$('video').videoHeight;
  $('cameraStatus').textContent='Camera connected · loading OCR model…';await prepareOcr(run);
  if(run!==epoch)return;
  running=true;starting=false;resetPresence();$('cameraStatus').textContent='Ready';recognitionLoop(run);
 }catch(e){if(run===epoch){error(e.message);frameReady=false;stopCamera()}}
}
async function poll(){
 if(!token||polling)return;polling=true;const lane=$('lane').value;
 try{
  const gate=await api('/api/browser-gate/state?lane='+lane);
  const summary=await api('/api/public/summary');
  const counts=summary.bayCounts||summary.counts||{};
  $('available').textContent=counts.assignable??summary.available??'—';
  $('occupied').textContent=counts.confirmedOccupied??summary.occupied??'—';
  $('inside').textContent=counts.vehiclesInside??summary.vehiclesInside??'—';
  if(lane!==$('lane').value)return;
  const auth=gate.authorization;
  if(!owned&&auth?.decision==='approved'&&['pending','acknowledged'].includes(auth.status)&&(!submitted||auth.requestId===submitted.eventId)){owned=auth.id;ackSeen=0;completed=false;latched=true;$('lane').disabled=true}
  const relevant=owned&&auth?.id===owned;
  if(owned&&!relevant){
   const old=gate.authorizationHistory?.find(item=>item.id===owned);
   if(old&&['crossed','expired'].includes(old.status)){owned=null;submitted=null;$('lane').disabled=false;$('crossing').textContent=old.status==='crossed'?'Simulated crossing confirmed':'Authorization expired';}
  }
  $('arm').classList.toggle('open',relevant&&['open','raising'].includes(gate.barrier));
  $('barrier').textContent=relevant&&['open','raising'].includes(gate.barrier)?'Open':'Closed';
  if(!relevant)return;
  $('plate').textContent=auth.plate;
  $('decision').className='decision approved';$('decision').textContent='Access approved';
  $('bay').textContent=(lane==='exit'?'Previous slot: ':'Assigned slot: ')+(auth.bay||'—');
  if(lane==='entrance'&&auth.bay)say(auth.id+':entry','Welcome to Mapúa University! Please proceed to parking slot '+auth.bay.replace('-',' ')+'.');
  if(auth.status==='expired'){error('Authorization expired; remove the plate before trying again');owned=null;submitted=null;$('lane').disabled=false;$('crossing').textContent='Authorization expired';return}
  if(auth.status==='crossed'){
   completed=true;owned=null;submitted=null;$('lane').disabled=false;$('arm').classList.remove('open');$('barrier').textContent='Closed';$('crossing').textContent='Simulated crossing confirmed';
   if(lane==='exit'){$('bay').textContent=(summary.bayCounts&&auth.bay?'Previous slot: '+auth.bay:'Previous slot: —');say(auth.id+':exit','Thank you for visiting Mapúa University. Have a safe trip!');}
   return;
  }
  if(gate.canAck&&auth.commandId){const ack=await api('/api/browser-gate/ack',{commandId:auth.commandId});if(!ack.ok)throw Error(ack.reason||ack.error||'Barrier acknowledgment failed');return}
  if(gate.canCross&&auth.visitId){
   if(!ackSeen)ackSeen=performance.now();
   const remaining=Math.max(0,5000-(performance.now()-ackSeen));$('crossing').textContent=remaining?'Automatic crossing in '+Math.ceil(remaining/1000)+' seconds':'Confirming simulated crossing…';
   if(!remaining&&!crossing){crossing=true;try{const result=await api('/api/browser-gate/cross',{visitId:auth.visitId,direction:lane==='entrance'?'inward':'outward',simulated:true,authorizationId:auth.id,requestId:'browser-cross-'+auth.id});if(!result.ok)throw Error(result.reason||result.error||'Crossing failed')}finally{crossing=false}}
  }
 }catch(e){error(e.message);if([401,403].includes(e.status)){stopCamera();owned=null;submitted=null;$('lane').disabled=false;}}finally{polling=false}
}
$('start').onclick=startCamera;$('stop').onclick=stopCamera;
$('lane').onchange=()=>{try{sessionStorage.setItem('parkpulse-kiosk-lane',$('lane').value)}catch(_){}if(running||starting)stopCamera();resetPresence();submitted=null;$('plate').textContent='—';$('decision').textContent='Awaiting plate';$('decision').className='decision';$('bay').textContent='Parking slot: —';$('crossing').textContent='No active crossing';poll()};
$('voice').onclick=()=>say(crypto.randomUUID(),'Welcome to Mapúa University. Voice announcements are enabled.');
window.addEventListener('pagehide',stopCamera);
try{const lane=sessionStorage.getItem('parkpulse-kiosk-lane');if(['entrance','exit'].includes(lane))$('lane').value=lane}catch(_){}
poll();setInterval(poll,900);
