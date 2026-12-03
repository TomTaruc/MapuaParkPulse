'use strict';
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('browser_gate.js','utf8');
new vm.Script(source);
const fn=source.slice(source.indexOf('function readPlate('),source.indexOf('async function submit('));
const ctx=vm.createContext({Number,String});
vm.runInContext("let candidate='',candidateCount=0,candidateScores=[],blankReads=0,latched=false;\n"+fn,ctx);
const plate={text:'ABC1234\n',confidence:98};
ctx.sample=plate;
assert.equal(vm.runInContext('readPlate(sample)',ctx),null);
assert.equal(vm.runInContext('readPlate(sample).plate',ctx),'ABC1234');
vm.runInContext('latched=true',ctx);
for(let i=0;i<10;i++)assert.equal(vm.runInContext('readPlate(sample)',ctx),null);
ctx.blank={text:'',confidence:0};
for(let i=0;i<2;i++)vm.runInContext('readPlate(blank)',ctx);
assert.equal(vm.runInContext('readPlate(sample)',ctx),null);
for(let i=0;i<3;i++)vm.runInContext('readPlate(blank)',ctx);
assert.equal(vm.runInContext('readPlate(sample)',ctx),null);
assert.equal(vm.runInContext('readPlate(sample).plate',ctx),'ABC1234');
ctx.bad={text:'BCD99OO',confidence:99};
assert.equal(vm.runInContext('readPlate(bad)',ctx),null);
assert.equal(vm.runInContext('readPlate(bad)',ctx),null);
console.log('PASS browser OCR presence, exact format and repeat confirmation (mock readings)');

vm.runInContext("candidate='';candidateCount=0;candidateScores=[];latched=false",ctx);
ctx.medium={text:'.ABC1234',confidence:83};
assert.equal(vm.runInContext('readPlate(medium)',ctx),null);
assert.equal(vm.runInContext('readPlate(medium)',ctx),null);
assert.equal(vm.runInContext('readPlate(medium).plate',ctx),'ABC1234');
vm.runInContext("candidate='';candidateCount=0;candidateScores=[]",ctx);
ctx.low={text:'ABC1234',confidence:79};
for(let i=0;i<5;i++)assert.equal(vm.runInContext('readPlate(low)',ctx),null);
ctx.different={text:'XYZ4321',confidence:83};
assert.equal(vm.runInContext('readPlate(medium)',ctx),null);
assert.equal(vm.runInContext('readPlate(different)',ctx),null);
assert.equal(vm.runInContext('readPlate(medium)',ctx),null);
console.log('PASS moderate-confidence confirmation, punctuation, and conflicting/low-confidence rejection');

vm.runInContext("candidate='';candidateCount=0;candidateScores=[];latched=false",ctx);
for(const text of ['ABC.1234','ABC1.234','AB C1234','ABC1234\nXYZ5678','ABC12O4']){
 ctx.bad={text,confidence:99};
 for(let i=0;i<3;i++)assert.equal(vm.runInContext('readPlate(bad)',ctx),null);
}
console.log('PASS higher confidence, interior noise rejection and exact plate format');
