const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture(initial = null, legacy = null, legacyError = null) {
  let session = initial, listener, reloads = 0;
  const storage=new Map(legacy ? [['mf-research-refresh-v1',legacy]] : []);
  const button = {}, form = {hidden:true, elements:{email:{value:'test@example.invalid'},password:{value:'test'}}, querySelector:()=>button};
  const logout = {}, message = {}, body = {};
  const auth = {
    getSession: async()=>({data:{session},error:null}),
    refreshSession: async()=>{if(legacyError)return {error:{status:legacyError}};session={access_token:'restored',user:{id:'test-user'}};listener('TOKEN_REFRESHED');return {data:{session},error:null}},
    signInWithPassword: async()=>{session={access_token:'test-token',user:{id:'test-user'}};listener('SIGNED_IN');return {error:null}},
    signOut: async()=>{session=null;listener('SIGNED_OUT');return {error:null}},
    onAuthStateChange: fn=>{listener=fn}
  };
  const document={body,hidden:false,addEventListener(){},getElementById:id=>({cloudForm:form,siteLogout:logout,siteStatus:message})[id]};
  const ctx={DotAuthSdk:{createClient:()=>({auth})},document,window:{addEventListener(){}},
    localStorage:{getItem:k=>storage.get(k)||null,removeItem:k=>storage.delete(k)},location:{reload(){reloads++}},setTimeout:fn=>queueMicrotask(fn)};
  const code=fs.readFileSync(path.join(process.env.DOT_DRAFT_ROOT,'dist/site-auth.js'),'utf8');
  const shared=vm.runInNewContext(code+'\n;siteAuth',ctx);
  return {shared,form,logout,message,body,storage,reloads:()=>reloads};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
test('restores existing session and notifies subscribers',async()=>{
  const f=fixture({access_token:'existing',user:{id:'test-user'}});await tick();
  let seen;f.shared.subscribe(s=>seen=s);assert.equal(seen.user.id,'test-user');
  assert.equal(f.form.hidden,true);assert.equal(f.logout.hidden,false);
});
test('login clears password and logout reloads without retaining prior view',async()=>{
  const f=fixture();await tick();await f.form.onsubmit({preventDefault(){}});await tick();
  assert.equal(f.form.elements.password.value,'');assert.equal(f.form.hidden,true);
  await f.logout.onclick();await tick();assert.equal(f.reloads(),1);assert.equal(f.body.hidden,true);
});
test('cloud and DOT use the shared session without a second password form',()=>{
  const read=n=>fs.readFileSync(path.join(process.env.DOT_DRAFT_ROOT,'dist',n),'utf8');
  const cloud=read('cloud.js'),dot=read('dot-dashboard.js'),html=read('index.html');
  assert.match(cloud,/siteAuth\.subscribe\(applyCloudSession\)/);
  assert.match(cloud,/next\.user\?\.id!==MF_UID/);
  assert.match(dot,/siteAuth\.subscribe\(/);
  assert.match(html,/dot-auth-sdk\.js"><\/script><script src="site-auth\.js"><\/script><script src="cloud\.js/);
});
test('migrates a valid legacy session and preserves it on transient failure',async()=>{
  const good=fixture(null,'legacy');await tick();let seen;good.shared.subscribe(s=>seen=s);
  assert.equal(seen.user.id,'test-user');assert.equal(good.storage.size,0);
  const transient=fixture(null,'legacy',503);await tick();assert.equal(transient.storage.size,1);
});
