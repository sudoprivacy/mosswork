import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';

const require = createRequire(new URL('../../dashboard/package.json', import.meta.url));
const {build} = require('esbuild');
const {JSDOM} = require('jsdom');
const {outputFiles} = await build({
  entryPoints: [fileURLToPath(new URL('../login/main.tsx', import.meta.url))],
  bundle: true, write:false, format:'iife', jsx:'automatic',
  nodePaths:[fileURLToPath(new URL('../../dashboard/node_modules',import.meta.url))],
  loader:{'.css':'empty'}, define:{'process.env.NODE_ENV':'"production"'},
  plugins:[{name:'native', setup(b){
    b.onResolve({filter:/^\/wails\/runtime\.js$/},()=>({path:'runtime', namespace:'native'}));
    b.onLoad({filter:/.*/,namespace:'native'},()=>({contents:'export const Call={ByName:(...args)=>window.nativeCall(...args)}'}));
  }}],
});
const origin = 'https://event.example';

for (const suffix of ['?handoff_token=ht_once','#handoff_token=ht_once']) {
  test('native claim, Turnstile and SMS sign-in with '+suffix[0], async()=>{
    const dom=new JSDOM('<div id="login-root"></div>', {runScripts:'outside-only',url:'https://wails.localhost/login.html'+suffix});
    try {
      const {window}=dom;
      const calls=[];
      window.nativeCall=async(method,...args)=>{
        const name=method.split('.').at(-1);
        calls.push([name,...args]);
        if(name==='GetCompanyMode')return origin;
        if(name==='GetSettings')return {locale:'en'};
        if(name==='GetBootstrapStatus')return {};
        if(name==='GetCompanyPhoneCaptcha')return {provider:'turnstile',challenge_url:origin+'/api/auth/phone/challenge'};
        if(name==='ConsumeCompanyHandoff')return {phone:'13800138000',voucher_code:'CARD-1',next_send_in:1};
        if(name==='SendCompanyPhoneCode')return {sent:suffix.startsWith('?'),next_send_in:45};
      };
      window.eval(outputFiles[0].text);
      const q=s=>window.document.querySelector(s);
      for(let i=0;i<150 && !q('code');i++)await delay(20);
      assert.equal(window.location.href,'https://wails.localhost/login.html');
      assert.deepEqual(calls.filter(c=>c[0]==='ConsumeCompanyHandoff'),[['ConsumeCompanyHandoff',origin,'ht_once']]);
      assert.equal(q('#company-phone').value,'13800138000');
      assert.equal(q('code').textContent,'CARD-1');
      const frame=q('iframe');
      const notify=(source,token)=>window.dispatchEvent(new window.MessageEvent('message',{
        origin,source,data:{type:'mosswork-phone-challenge',token},
      }));
      notify(window,'unrelated');await delay(5);assert.equal(q('.code-send').disabled,true);
      notify(frame.contentWindow,'widget-response');await delay(5);
      assert.equal(q('.code-send').disabled,true);
      assert.match(q('.code-send').textContent,/1s/);
      for(let i=0;i<100 && q('.code-send').disabled;i++)await delay(20);
      assert.equal(q('.code-send').disabled,false);
      q('.code-send').click();await delay(10);
      assert.deepEqual(calls.find(c=>c[0]==='SendCompanyPhoneCode'),['SendCompanyPhoneCode',origin,'13800138000','widget-response']);
      assert.equal(q('.code-send').disabled,true);
      assert.match(q('.code-send').textContent,/45s/);
      assert.match(window.document.body.textContent,suffix.startsWith('?') ? /Code sent\. Check your phone/ : /Request a code after the countdown/);
      const code=q('#company-code');
      Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set.call(code,'123456');
      code.dispatchEvent(new window.Event('input',{bubbles:true}));await delay(5);
      q('.login').click();await delay(10);
      assert.deepEqual(calls.find(c=>c[0]==='LoginCompanyPhone'),['LoginCompanyPhone',origin,'13800138000','123456',true]);
    } finally {dom.window.close();}
  });
}
