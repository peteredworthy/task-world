import {chromium} from '/Users/peter/.codex/worktrees/architecture-recovery-4039/task-world/ui/node_modules/playwright/index.mjs';
import {readFileSync,writeFileSync} from 'node:fs';import {createHash} from 'node:crypto';
const root='/Users/peter/.codex/worktrees/architecture-recovery-4039/task-world/';
const files=['ui/src/components/dashboard/RunDetail.tsx','ui/src/components/dashboard/RunCard.tsx','ui/src/components/dashboard/StepTimeline.tsx','ui/src/hooks/useApi.ts','src/orchestrator/api/routers/runs.py'];
const hashes=()=>Object.fromEntries(files.map(f=>[f,createHash('sha256').update(readFileSync(root+f)).digest('hex')]));
const initial=hashes();const browser=await chromium.launch({headless:true});const page=await browser.newPage({viewport:{width:1440,height:1200}});const requests=[],responses=[];
page.on('request',r=>{if(new URL(r.url()).pathname.startsWith('/api/'))requests.push({time:Date.now(),url:r.url()});});
page.on('response',async r=>{if(r.url().includes('/api/runs/verifier')){try{responses.push({url:r.url(),status:r.status(),body:await r.json()});}catch{}}});
try{
await page.goto('http://127.0.0.1:18264/runs/verifier-unavailable/history');await page.waitForTimeout(2500);
const unavailable=await page.locator('body').innerText();await page.screenshot({path:'/private/tmp/verifier-r06-current-unavailable.png',fullPage:true});
await page.request.post('http://127.0.0.1:18263/verifier/available');await page.waitForTimeout(11500);
const available=await page.locator('body').innerText();await page.screenshot({path:'/private/tmp/verifier-r06-current-available.png',fullPage:true});
await page.goto('http://127.0.0.1:18264/runs/verifier-stopping/history');await page.waitForTimeout(12000);
const stopping=await page.locator('body').innerText();const beforeTerminal=Date.now();await page.request.post('http://127.0.0.1:18263/verifier/terminal');await page.waitForTimeout(12500);
const terminal=await page.locator('body').innerText();await page.getByText('Touch the repo',{exact:true}).click();await page.waitForTimeout(500);
const expanded=await page.locator('body').innerText();await page.screenshot({path:'/private/tmp/verifier-r06-current-terminal.png',fullPage:true});
const result={source_digests:initial,final_source_digests:hashes(),requests,responses,dom:{unavailable,available,stopping,terminal,expanded},assertions:{unavailableNotice:unavailable.includes('Progress unavailable'),availableRecovers:!available.includes('Progress unavailable'),stoppingPolls:requests.filter(r=>r.url.includes('verifier-stopping/activity?')&&r.time<beforeTerminal).length>=2,terminalFinalFetch:requests.some(r=>r.url.includes('verifier-stopping/activity?')&&r.time>=beforeTerminal),terminalHeader:terminal.includes('CANCELLED'),finalActivityVisible:expanded.includes('VERIFIER FINAL ACTIVITY ARRIVED'),sameSource:JSON.stringify(initial)===JSON.stringify(hashes())}};
writeFileSync('/private/tmp/verifier-r06-current.json',JSON.stringify(result,null,2));console.log(JSON.stringify(result.assertions));
}catch(e){console.error(e);process.exitCode=1;}finally{await browser.close();}
