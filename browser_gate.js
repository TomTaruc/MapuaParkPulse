'use strict';
const $=id=>document.getElementById(id);
const compactCanvas=document.createElement('canvas');
let token=crypto.randomUUID();try{token=sessionStorage.getItem('parkpulse-kiosk-v12')||token;sessionStorage.setItem('parkpulse-kiosk-v12',token)}catch(_){}
let stream=null,running=false,starting=false,epoch=0,frameReady=false,ocrSeq=0,ocrPending=null,polling=false,submitting=false,owned=null,submitted=null,ackSeen=0,completed=false,crossing=false,candidate='',candidateCount=0,candidateScores=[],blankReads=0,latched=false,spoken=new Set();
const wait=ms=>new Promise(r=>setTimeout(r,ms));
function error(msg){$('error').textContent=msg||''}
async function api(path,body){
 const res=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json',...(path.startsWith('/api/browser-gate/')?{'X-ParkPulse-Kiosk':token}:{})},...(body===undefined?{}:{body:JSON.stringify(body)})});
 let result;try{result=await res.json()}catch(_){throw Error('Server unavailable')}
 if(!res.ok && !result.authorizationId){const e=Error(result.error||result.detail||('HTTP '+res.status));e.status=res.status;throw e;}
 return result;
}
function say(key,message){if(spoken.has(key))return;spoken.add(key);if(!$('audio').checked||!window.speechSynthesis)return;try{const speech=new SpeechSynthesisUtterance(message);speech.lang='en-PH';speech.volume=Number($('volume').value);speechSynthesis.cancel();speechSynthesis.speak(speech)}catch(_){}}
function resetPresence(){candidate='';candidateCount=0;candidateScores=[];blankReads=0;latched=false}
function stopCamera(){epoch++;running=false;starting=false;if(stream){stream.getTracks().forEach(t=>t.stop());stream=null}$('video').srcObject=null;$('start').disabled=false;$('stop').disabled=true;$('cameraStatus').textContent='Camera stopped';if(ocrPending){frameReady=false;ocrPending.reject(Error('Camera stopped'));ocrPending=null}resetPresence()}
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
function capture(fullResolution=false){
 const video=$('video'),canvas=$('crop'),sw=video.videoWidth,sh=video.videoHeight;
 if(!sw||!sh)return null;
 const x=Math.floor(sw*.08),y=Math.floor(sh*.23),cw=Math.floor(sw*.84),ch=Math.floor(sh*.54);
 canvas.width=Math.min(720,cw);canvas.height=Math.max(1,Math.round(canvas.width*ch/cw));
 const ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(video,x,y,cw,ch,0,0,canvas.width,canvas.height);
 const w=canvas.width,h=canvas.height,img=ctx.getImageData(0,0,w,h),d=img.data;
 const gray=new Uint8Array(w*h),hist=new Uint32Array(256);
 for(let i=0,p=0;i<d.length;i+=4,p++){const v=(77*d[i]+150*d[i+1]+29*d[i+2])>>8;gray[p]=v;hist[v]++}
 // Find a bright paper/screen plate on a dark surrounding image. If the
 // candidate isn't a plausible rectangle, preserve the original ROI.
 let sum=0,total=w*h;for(let i=0;i<256;i++)sum+=i*hist[i];
 let weight=0,part=0,best=-1,threshold=127;
 for(let i=0;i<256;i++){weight+=hist[i];part+=i*hist[i];if(!weight||weight===total)continue;
  const diff=part/weight-(sum-part)/(total-weight),score=weight*(total-weight)*diff*diff;
  if(score>best){best=score;threshold=i}
 }
 const bright=Math.max(135,threshold+12);let left=w,right=-1,top=h,bottom=-1;
 const rows=new Uint32Array(h),cols=new Uint32Array(w);
 for(let r=0;r<h;r++)for(let c=0;c<w;c++)if(gray[r*w+c]>=bright){rows[r]++;cols[c]++}
 for(let r=0;r<h;r++)if(rows[r]>=w*.13){top=Math.min(top,r);bottom=r}
 for(let c=0;c<w;c++)if(cols[c]>=h*.13){left=Math.min(left,c);right=c}
 const bw=right-left+1,bh=bottom-top+1;
 let x0=0,y0=0,x1=w,y1=h;
 const isolated=bw>=w*.25&&bh>=h*.2&&bw/bh>=1.4&&bw/bh<=7&&bw<w*.96&&bh<h*.98;
 if(isolated){
  // Crop INSIDE the bright rectangle. A dark surround confuses line OCR.
  const inset=Math.max(1,Math.round(bh*.025));x0=left+inset;y0=top+inset;x1=right-inset+1;y1=bottom-inset+1;
 }
 const ww=x1-x0,hh=y1-y0,cropHist=new Uint32Array(256);
 for(let r=y0;r<y1;r++)for(let c=x0;c<x1;c++)cropHist[gray[r*w+c]]++;
 let lo=0,hi=255,n=0;while(lo<255&&(n+=cropHist[lo])<ww*hh*.025)lo++;
 n=0;while(hi>0&&(n+=cropHist[hi])<ww*hh*.025)hi--;
 const range=Math.max(45,hi-lo),pixels=new Uint8Array(ww*hh);
 for(let r=0,p=0;r<hh;r++)for(let c=0;c<ww;c++,p++){
  pixels[p]=Math.max(0,Math.min(255,Math.round((gray[(r+y0)*w+c+x0]-lo)*255/range)));
 }
 if(isolated){
  // Remove only tiny disconnected dark flecks (not letter-sized strokes).
  const seen=new Uint8Array(pixels.length),queue=new Int32Array(pixels.length);
  for(let i=0;i<pixels.length;i++){
   if(seen[i]||pixels[i]>=125)continue;
   let tail=1,head=0;queue[0]=i;seen[i]=1;
   let minX=ww,maxX=0,minY=hh,maxY=0;
   while(head<tail){
    const q=queue[head++],cx=q%ww,cy=Math.floor(q/ww);
    minX=Math.min(minX,cx);maxX=Math.max(maxX,cx);minY=Math.min(minY,cy);maxY=Math.max(maxY,cy);
    for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){
     const xx=cx+dx,yy=cy+dy;if(xx<0||xx>=ww||yy<0||yy>=hh)continue;
     const k=yy*ww+xx;if(!seen[k]&&pixels[k]<125){seen[k]=1;queue[tail++]=k}
    }
   }
   if(maxY-minY+1<hh*.10&&maxX-minX+1<hh*.10&&tail<hh*hh*.01)
    for(let k=0;k<tail;k++)pixels[queue[k]]=255;
  }
 }
 // White margin prevents touching edges; never pad with the dark background.
 const pad=isolated?Math.max(8,Math.round(hh*.12)):0,ow=ww+2*pad,oh=hh+2*pad;
 const out=ctx.createImageData(ow,oh);out.data.fill(255);
 for(let r=0;r<hh;r++)for(let c=0;c<ww;c++){
  const p=((r+pad)*ow+c+pad)*4,v=pixels[r*ww+c];
  out.data[p]=out.data[p+1]=out.data[p+2]=v;
 }
 canvas.width=ow;canvas.height=oh;canvas.getContext('2d').putImageData(out,0,0);
 // Keep small/distant plates at native resolution. Large, clean isolated
 // plates need fewer pixels for line recognition. The next distinct frame
 // uses the full original crop whenever compact recognition is uncertain.
 if(!fullResolution&&isolated&&ow>560&&oh*560/ow>=96){
  compactCanvas.width=560;compactCanvas.height=Math.round(oh*560/ow);
  const compact=compactCanvas.getContext('2d');
  compact.imageSmoothingEnabled=true;compact.imageSmoothingQuality='high';
  compact.drawImage(canvas,0,0,compactCanvas.width,compactCanvas.height);
  return compactCanvas.toDataURL('image/png');
 }
 return canvas.toDataURL('image/png');
}
function readPlate(result){
 // Trim surrounding punctuation only; never guess or substitute characters.
 const raw=String(result.text||'').toUpperCase().trim().replace(/^[^A-Z0-9]+|[^A-Z0-9]+$/g,'').replace(/^([A-Z]{3})[ \t]+([0-9]{4})$/,'$1$2');
 const confidence=Number(result.confidence)/100;
 if(!raw){blankReads++;candidate='';candidateCount=0;candidateScores=[];if(blankReads>=3)latched=false;return null}
 blankReads=0;
 if(!/^[A-Z]{3}[0-9]{4}$/.test(raw)||!Number.isFinite(confidence)||confidence<.80||confidence>1){candidate='';candidateCount=0;candidateScores=[];return null}
 if(latched)return null;
 if(candidate!==raw){candidate=raw;candidateCount=0;candidateScores=[]}
 candidateCount++;candidateScores.push(confidence);candidateScores=candidateScores.slice(-3);
 const strong=candidateScores.slice(-2);
 if(strong.length===2&&strong.every(v=>v>=.85))return {plate:raw,confidence:Math.min(...strong),confirmationScores:strong};
 if(candidateScores.length===3&&candidateScores.every(v=>v>=.80))return {plate:raw,confidence:Math.min(...candidateScores),confirmationScores:[...candidateScores]};
 return null;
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
  if(response.ok&&id){owned=id;ackSeen=0;completed=false;$('decision').className='decision approved';$('decision').textContent='Access approved';$('bay').textContent='Parking slot: '+(response.bay||response.visit?.bay||'—');$('lane').disabled=true;if(body.lane==='exit')say(id+':exit','Thank you for visiting Mapúa University. Have a safe trip!')}
  else{$('decision').className='decision denied';$('decision').textContent='Access denied · '+(response.detail||response.display||response.reason||'Not authorized');$('bay').textContent='No new parking assignment';say(body.eventId,'Access denied. '+(response.detail||'Vehicle not authorized.'))}
 }catch(e){error(e.message+' — remove the plate before trying again.')}finally{submitting=false;if(!owned)$('lane').disabled=false}
}
async function recognitionLoop(run){
 let lastFrame=-1,fullNext=false;
 while(running&&run===epoch&&token){
  if(owned||submitting){await wait(200);continue}
  try{
   const video=$('video'),frame=video.currentTime;
   // Never count the same stalled video frame as a second confirmation.
   if(video.readyState<2||frame===lastFrame){await wait(40);continue}
   const full=fullNext;fullNext=false;
   const image=capture(full);if(!image){await wait(40);continue}
   lastFrame=frame;
   const result=await ocr('read',image,25000);
   if(!running||run!==epoch)return;
   const prior=candidate;
   const read=readPlate(result);
   // Weak, malformed or conflicting compact reads trigger full-resolution
   // recovery on a fresh frame; thresholds and consensus stay unchanged.
   if(!full&&!latched&&(!candidate||Number(result.confidence)<85||(prior&&candidate!==prior)))fullNext=true;
   $('cameraStatus').textContent=latched?'Plate processed — remove it from view':read?'Plate confirmed: '+read.plate:result.text?.trim()?'Checking '+String(result.text).trim().slice(0,20)+' ('+Math.round(Number(result.confidence)||0)+'%) · '+(candidateCount?candidateCount+' matching read'+(candidateCount===1?'':'s'):'hold plate steady'):'Scanning for a clear plate…';
   if(read)await submit(read,run);
  }catch(e){if(run!==epoch)return;frameReady=false;stopCamera();$('cameraStatus').textContent='OCR/camera failed — press Start camera to retry';error(e.message);return}
  await wait(40);
 }
}
async function startCamera(){
 if(starting||running||!token)return;
 starting=true;const run=++epoch;$('start').disabled=true;$('stop').disabled=false;error('');
 try{
  if(!navigator.mediaDevices?.getUserMedia)throw Error('HTTPS camera access is unavailable');
  const captureStream=await navigator.mediaDevices.getUserMedia({video:{width:{ideal:960},height:{ideal:540},facingMode:{ideal:'environment'}},audio:false});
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
  const [gate,summary]=await Promise.all([api('/api/browser-gate/state?lane='+lane),api('/api/public/summary')]);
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
  if(lane==='exit'&&['pending','acknowledged'].includes(auth.status))say(auth.id+':exit','Thank you for visiting Mapúa University. Have a safe trip!');
  if(auth.status==='expired'){error('Authorization expired; remove the plate before trying again');owned=null;submitted=null;$('lane').disabled=false;$('crossing').textContent='Authorization expired';return}
  if(auth.status==='crossed'){
   completed=true;owned=null;submitted=null;$('lane').disabled=false;$('arm').classList.remove('open');$('barrier').textContent='Closed';$('crossing').textContent='Simulated crossing confirmed';
   if(lane==='exit'){$('bay').textContent=(summary.bayCounts&&auth.bay?'Previous slot: '+auth.bay:'Previous slot: —');}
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
