const { chromium } = require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const base=process.env.GALLERY_TEST_URL || 'http://127.0.0.1:19872';
 const output=process.env.GALLERY_SCREENSHOTS || '/tmp/photo-days-fixture';
 require('node:fs').mkdirSync(output,{recursive:true});
 const browser=await chromium.launch({headless:true,args:['--no-sandbox']});
 const page=await browser.newPage({viewport:{width:1100,height:850},colorScheme:'dark'});
 const errors=[];page.on('pageerror',e=>errors.push(String(e)));
 await page.goto(base);
 assert.equal((await page.request.get(base+'/api/upload/sync')).status(),401);
 const login=await page.request.post(base+'/api/login',{headers:{'x-requested-with':'photocloud'},data:{u:'tester',p:'Local-gallery-123456'}});
 assert.equal(login.status(),200,await login.text());
 await page.reload();
 await page.waitForFunction(()=>st.list.length===78,null,{timeout:20000});
 assert.deepEqual(await page.evaluate(()=>[upByteSize(1000),upByteSize(1000000),upByteSize(1048576),upByteSize(1000000000),sizeStr(1024),formatBitrate(125000)]),
   ['1,0 КБ','1,0 МБ','1,0 МБ','1,00 ГБ','1,0 МБ','1 Мбит/с']);
 assert.deepEqual(await page.evaluate(()=>[
   {v:1,progress:12345,total:44346}, {v:1,progress:4,total:4,total_exact:true},
   {progress:5}, {v:1,progress:6,total:5}, {v:1,progress:null}
 ].map(ix=>indexBanner(ix).replace(/\s/g,' '))),[
   'Обновляю список… 12 345 из 44 346','Обновляю список… 4 из 4',
   'Сканирую папки… найдено 5','Обновляю список… найдено 6','Обновляю список…'
 ]);
 const poll={headers:{'X-Poll':'1'}};
 const me=await (await page.request.get(base+'/api/me',poll)).json();
 assert(me.session_left>0);
 const snapshot=await page.request.get(base+'/api/upload/sync',poll);
 assert.equal(snapshot.status(),200,await snapshot.text());
 assert((await snapshot.json()).extensions.includes('.jpg'));
 assert(await page.locator('#phone-nav').isHidden());
 assert(await page.locator('#up-button').isVisible());
 assert(await page.locator('#folders .folder[title="Camera"]').isVisible());
 const phone=await browser.newPage({hasTouch:true,storageState:await page.context().storageState()});
 phone.on('pageerror',e=>errors.push(String(e)));
 await phone.setViewportSize({width:320,height:740});
 await phone.addInitScript(()=>{window.PhotoCloudApp={postMessage:s=>window.syncAction=s};});
 await phone.goto(base);
 await phone.waitForFunction(()=>st.list.length===78);
 // The Android share bridge requires a programmatic click after admin login.
 assert(await phone.locator('#up-button').isHidden());
 await phone.evaluate(()=>{
   const button=document.getElementById('up-button');
   if (!button.hidden && !document.getElementById('main').hidden) button.click();
 });
 await phone.locator('#up-modal').waitFor();
 await phone.locator('#up-close').click();
 assert(await phone.locator('#up-modal').isHidden());
 // A single pinch can deliver many moves, including reversals, over empty grid space.
 const pinchSteps=await phone.evaluate(()=>{
   const initial=Z.cols;
   Z.cols=4;relayout(false);
   const result=[];
   function send(type,d,target=document){
     const touches=d?[160-d,160+d].map(clientX=>({clientX,clientY:280})):[];
     const event=new Event(type,{bubbles:true,cancelable:true});
     Object.defineProperty(event,'touches',{value:touches});
     target.dispatchEvent(event);
   }
   for(const [selector,distances] of [['#grid',[130,125,105,75,40,15,140]],['#grid .tile',[20,45,80,120,145]]]){
     send('touchstart',distances[0],document.querySelector(selector));
     for(const d of distances.slice(1)){send('touchmove',d);result.push(Z.cols);}
     send('touchend',0);
   }
   setCols(initial,zoomAnchor(160,280));
   return result;
 });
 assert.deepEqual(pinchSteps,[4,5,5,5,5,5,4,4,4,4]);
 await phone.locator('#nav-sync').click();
 assert.equal(await phone.evaluate(()=>window.syncAction),'sync');
 await phone.locator('#nav-settings').click();
 assert.equal(await phone.evaluate(()=>window.syncAction),'settings');
 await phone.locator('#nav-albums').click();
 assert(await phone.locator('#albums-panel').isVisible());
 const albums=phone.locator('#albums-panel');
 await albums.tap({position:{x:10,y:12}});
 assert(await albums.isVisible());
 await phone.touchscreen.tap(160,20);
 assert(await albums.isHidden());
 assert.equal(await phone.evaluate(()=>st.folder),'');
 await phone.locator('#nav-albums').click();
 await albums.locator('form button').click();
 assert(await albums.isHidden());
 await phone.locator('#nav-albums').click();
 assert(await phone.locator('#folders').isHidden());
 assert.equal(await phone.locator('#folders .folder').count(),0);
 await phone.locator('#album-links button').filter({hasText:'Camera'}).click();
 await phone.waitForFunction(()=>st.folder==='Camera' && st.list.length===1);
 await phone.locator('#nav-home').click();
 await phone.waitForFunction(()=>st.folder==='' && st.list.length===78);
 assert(await phone.locator('#folders').isHidden());
 await phone.evaluate(()=>selStart());
 assert(await phone.locator('#phone-nav').isHidden());
 await phone.evaluate(()=>selEnd());
 assert(await phone.locator('#phone-nav').isVisible());
 // The floating banner must not move photos or reappear on a progress tick.
 await phone.evaluate(()=>{stopPoll(); banner(null); scrollTo(0,0);});
 const gridY=await phone.evaluate(()=>gridTop());
 const notice=phone.locator('#banner');
 await phone.evaluate(()=>busyBanner(indexBanner({v:1,progress:12345,total:44346})));
 await phone.waitForFunction(()=>getComputedStyle($('banner')).opacity==='1');
 assert.equal(await phone.evaluate(()=>gridTop()),gridY);
 const edge=Math.max(2,Math.ceil(gridY-20));
 await phone.evaluate(y=>scrollTo(0,y),edge-1);
 await phone.waitForFunction(()=>L.lastY===scrollY);
 assert(await notice.isVisible());
 assert(await phone.locator('#pill').isHidden());
 await phone.evaluate(y=>scrollTo(0,y),edge);
 await phone.waitForFunction(()=>$('banner').classList.contains('retracted'));
 await phone.evaluate(y=>scrollTo(0,y),edge+100);
 await phone.waitForFunction(()=>getComputedStyle($('banner')).visibility==='hidden');
 await phone.evaluate(()=>{busyBanner(indexBanner({v:1,progress:12346,total:44346}));scrollBy(0,-3);});
 await phone.waitForFunction(y=>scrollY===y,edge+97);
 assert(await notice.isHidden());
 assert(await phone.locator('#pill').isVisible());
 await phone.waitForFunction(()=>Math.abs($('pill').getBoundingClientRect().top-galleryHeader.getBoundingClientRect().bottom-9)<1);
 await phone.evaluate(()=>scrollBy(0,-50));
 await phone.waitForFunction(()=>getComputedStyle($('banner')).opacity==='1');
 assert.match(await notice.innerText(),/12.346/);
 assert.equal(await phone.evaluate(()=>gridTop()),gridY);
 // The status stays above the month, even after a quick scroll reversal.
 const checkGap=()=>phone.waitForFunction(()=>{
   const date=$('pill').getBoundingClientRect(), tip=$('banner').getBoundingClientRect();
   return !$('pill').classList.contains('retracted') && !$('banner').classList.contains('retracted') &&
     tip.height>0 && Math.abs(date.top-tip.bottom-12)<1;
 });
 await checkGap();
 await phone.evaluate(()=>scrollBy(0,40));
 await phone.waitForFunction(()=>$('banner').classList.contains('retracted'));
 await phone.evaluate(()=>scrollBy(0,-35));
 await phone.waitForFunction(()=>getComputedStyle($('banner')).opacity==='1');
 await checkGap();
 await phone.waitForFunction(()=>getComputedStyle($('pill')).visibility==='hidden');
 assert(await phone.evaluate(()=>$('pill').getBoundingClientRect().bottom <= $('pill').parentElement.getBoundingClientRect().top));
 await phone.waitForFunction(()=>$('banner').getBoundingClientRect().top-galleryHeader.getBoundingClientRect().bottom<=12);
 assert.equal(await phone.evaluate(()=>gridTop()),gridY);
 await phone.evaluate(()=>scrollBy(0,80));
 await phone.waitForFunction(()=>$('banner').classList.contains('retracted'));
 await phone.evaluate(()=>banner('Ошибка', 'Повторить', ()=>false, true));
 await phone.waitForFunction(()=>getComputedStyle($('banner')).opacity==='1');
 assert(await phone.locator('#banner-btn').isVisible());
 await phone.evaluate(()=>{scrollTo(0,0);banner(null);});
 await phone.route('**/api/wake',route=>route.fulfill({status:503,body:'offline'}));
 await phone.evaluate(()=>wake());
 assert(await phone.locator('#banner.bad').isVisible());
 assert(await phone.locator('#banner-btn').isEnabled());
 for(const width of [320,360,390,430]){
   await phone.setViewportSize({width,height:740});
   assert(await phone.locator('#up-button').isHidden());
   assert(await phone.evaluate(()=>document.documentElement.scrollWidth<=innerWidth &&
     [...document.querySelectorAll('#phone-nav button,.tools .icon:not(#up-button)')].every(b=>{
       const r=b.getBoundingClientRect();
       return r.width>=48 && r.height>=48 && r.right<=innerWidth;
     })), 'Mobile controls overflow at '+width);
 }
 await phone.close();
 // Hold real viewer responses independently so sequential requests cannot pass.
 const viewer=await browser.newPage({storageState:await page.context().storageState()});
 viewer.on('pageerror',e=>errors.push(String(e)));
 await viewer.goto(base);
 await viewer.waitForFunction(()=>st.list.length===78 && st.pc==='up');
 for(const [i,first] of ['p','o','failure','swipe'].entries()){
   const id=await viewer.evaluate(i=>st.list[i][0],i);
   const routes=new Map(), counts={p:0,o:0};
   const pattern=new RegExp('/img/([po])/'+id+'(?:[?]|$)');
   let ready;
   const both=new Promise(resolve=>{ready=resolve});
   await viewer.route(pattern,route=>{
     const kind=new URL(route.request().url()).pathname.split('/')[2];
     counts[kind]++;
     routes.set(kind,route);
     if(routes.size===2)ready();
   });
   await viewer.evaluate(i=>openViewer(i),i);
   let deadline;
   try {
     await Promise.race([both,new Promise((_,reject)=>{
       deadline=setTimeout(()=>reject(new Error('Missing parallel requests '+JSON.stringify(counts))),10000);
     })]);
   } finally {clearTimeout(deadline);}
   assert(await viewer.evaluate(()=>VZ.shown===RANK.q));
   if(first==='swipe'){
     assert(await viewer.evaluate(i=>{
       const loads=V.loads.slice();
       show(i+1);
       return loads.length===2 && loads.every(l=>l.ctl.signal.aborted);
     },i));
     await Promise.all([...routes.values()].map(r=>r.abort()));
   }else if(first==='o'){
     await viewer.evaluate(()=>goOriginal());
     await routes.get('o').continue();
     await viewer.waitForFunction(()=>VZ.shown===RANK.o);
     await routes.get('p').abort();
   }else{
     if(first==='failure')await routes.get('o').abort();
     await routes.get('p').continue();
     await viewer.waitForFunction(()=>VZ.shown===RANK.p);
     if(first==='p')await routes.get('o').continue();
   }
   await viewer.waitForFunction(()=>!V.loads.length);
   if(first!=='swipe')assert.equal(await viewer.evaluate(()=>VZ.shown===RANK.o),first!=='failure');
   assert.deepEqual(counts,{p:1,o:1});
   await viewer.unroute(pattern);
 }
 await viewer.close();
 const results=[];
 for(const width of [390,768,1100]){
  await page.setViewportSize({width,height:850});
  // Приложение реагирует на смену ширины с debounce 150 мс.
  // Сначала дожидаемся его relayout, затем устанавливаем тестовые столбцы.
  await page.waitForFunction(()=>lastW===window.innerWidth,null,{timeout:5000});
  for(const cols of [2,3,5,8]){
   await page.evaluate(cols=>{Z.cols=cols;relayout(false)},cols);
   const data=await page.evaluate(()=>{
    const rows=L.rows.filter(r=>!r.h);
    const idx=rows.flatMap(r=>r.slots||Array.from({length:r.end-r.start},(_,i)=>r.start+i)).filter(i=>i!==null);
    const gaps=rows.flatMap(r=>r.slots||[]).filter(i=>i===null).length;
    return {idx, gaps, cols:Z.cols, count:st.list.length, labels:rows.flatMap(r=>r.labels||[]).map(x=>[x.start,x.n]),
     rows:rows.map(r=>({n:r.end-r.start,used:r.slots?.length??r.end-r.start,labels:(r.labels||[]).length,band:r.band})),
     overlaps:[...document.querySelectorAll('.dhead')].some(h=>{
      const tile=h.parentElement.querySelector('.tile'),a=h.getBoundingClientRect(),b=tile.getBoundingClientRect();return a.bottom>b.top+.5;
     }), wrong:[...document.querySelectorAll('.tile')].some(t=>
      Math.abs(t.getBoundingClientRect().height-L.tileH)>.5 ||
      Math.abs(t.getBoundingClientRect().width-L.tileH)>.5),
     narrowGaps:[...document.querySelectorAll('.day-spacer')].some(g=>Math.abs(g.getBoundingClientRect().width-L.tileH)>.5),
     mappings:idx.every(i=>{const r=L.rows[rowOfIndex(i)];return !r.h&&r.start<=i&&i<r.end})};
   });
   assert.deepEqual(data.idx,Array.from({length:78},(_,i)=>i));assert.equal(data.labels.length,7);
   assert.equal(data.gaps,0,'no empty tiles between days');
   assert(!data.overlaps);assert(!data.wrong,'photos must stay square');assert(!data.narrowGaps);
   assert.equal(await page.locator('.day-spacer').count(),0,'no blank spacer nodes');
   assert(data.mappings);
   assert.equal(data.cols,cols,`unexpected zoom after viewport resize: ${width}px`);
   assert(data.rows.slice(0,-1).every(r=>r.used===cols),
     `incomplete row at ${width}px/${cols} cols: ${JSON.stringify(data.rows.filter((r,i)=>i<data.rows.length-1&&r.used!==cols))}`);
   // Проверяем реальные стили папки с длинным названием на этом экране.
   const folder=await page.evaluate(()=>{
     const root=document.querySelector('#folders');
     const card=document.createElement('a');card.className='folder';
     const cover=document.createElement('div');cover.className='cover';
     const name=document.createElement('div');name.className='fname';
     name.append(document.createTextNode('Очень длинное название фотоархива за ноябрь 2026 года'));
     card.append(cover,name);root.append(card);
     const rect=name.getBoundingClientRect(),photo=cover.getBoundingClientRect(),style=getComputedStyle(name);
     const ok=style.whiteSpace==='normal'&&style.overflowWrap==='anywhere' &&
       rect.height>parseFloat(style.lineHeight)*2 && photo.bottom<=rect.top+1 &&
       photo.width>photo.height && name.scrollWidth<=name.clientWidth+1;
     name.textContent='Google Фото';
     const count=document.createElement('small');count.textContent='27 950 файлов';
     name.append(count);
     const compact=cover.getBoundingClientRect().height>name.getBoundingClientRect().height &&
       count.scrollWidth<=count.clientWidth+1;
     card.remove();
     return {ok:ok&&compact,whiteSpace:style.whiteSpace,wrap:style.overflowWrap,height:rect.height};
   });
   assert(folder.ok,`folder title is clipped at ${width}px: ${JSON.stringify(folder)}`);
   results.push({width,cols,rows:data.rows.length});
  }
 }
 await page.setViewportSize({width:1100,height:850});
 await page.waitForFunction(()=>lastW===window.innerWidth,null,{timeout:5000});await page.evaluate(()=>{Z.cols=5;relayout(false)});
 await page.waitForTimeout(1000);await page.screenshot({path:output+'/desktop.png'});
 await page.evaluate(()=>{selStart()});
 await page.locator('.dhead .mcheck').first().click();
 assert(await page.evaluate(()=>SEL.set.size>0));
 await page.setViewportSize({width:390,height:850});await page.evaluate(()=>{selEnd();Z.cols=3;relayout(false)});
 await page.waitForTimeout(500);await page.screenshot({path:output+'/mobile.png'});
 await page.evaluate(()=>{st.sort='name';relayout(false)});assert.equal(await page.locator('.dhead').count(),0);
 await page.locator('#up-button').click();
 await page.waitForFunction(()=>UP.available);
 assert.equal(await page.locator('#up-folder').evaluate(e=>e.tagName),'SELECT');
 assert(await page.locator('#up-folder').isHidden());
 assert(await page.locator('#up-submit').isHidden());
 // Fixtures contain placeholder bytes, so EXIF must be reported as unreadable.
 async function confirmExif(n) {
   await page.locator('#up-exif-yes').waitFor();
   assert((await page.locator('#up-exif-text').textContent()).includes('Не удалось проверить — '+n+'.'));
   assert.equal(await page.locator('#up-exif-count div').count(),Math.min(n,5));
   assert.equal((await page.locator('#up-exif-count').textContent()).endsWith('…'),n>5);
   await page.locator('#up-exif-yes').click();
 }
 const batch = Array.from({length:16},(_,i)=>({name:'queue-'+i+'.jpg',mimeType:'image/jpeg',buffer:Buffer.from('photo '+i)}));
 await page.locator('#up-files').setInputFiles(batch);
 assert.equal(await page.evaluate(()=>UP.files.length),16);
 await page.locator('#up-files').setInputFiles({name:'extra.jpg',mimeType:'image/jpeg',buffer:Buffer.from('extra')});
 assert.equal(await page.evaluate(()=>UP.files.length),17);
 await page.evaluate(()=>upPrepare([UP.files[0]]));
 assert.equal(await page.evaluate(()=>UP.files.length),17);
 await page.locator('#up-files').setInputFiles([]);
 assert.equal(await page.evaluate(()=>UP.files.length),17);
 assert.equal(await page.locator('#up-submit').textContent(),'Загрузить 17');
 await page.locator('#up-next').click();
 await page.selectOption('#up-folder','');
 page.once('dialog',d=>d.accept('Phone uploads'));
 await page.locator('#up-new-folder').click();
 assert.equal(await page.locator('#up-folder').inputValue(),'Phone uploads');
 await page.locator('#up-back').click();
 await page.locator('#up-history summary').click();
 await page.locator('#up-refresh').click();
 await page.locator('#up-next').click();
 await page.waitForFunction(()=>UP.available);
 assert.equal(await page.locator('#up-folder').inputValue(),'Phone uploads');
 await page.selectOption('#up-folder','');
 assert.equal(await page.locator('#up-folder').inputValue(),'');
 await page.locator('#up-next').click();
 assert.match(await page.locator('#up-review').textContent(),/17 .*Корень галереи/);
 await page.locator('#up-back').click();
 await page.locator('#up-back').click();
 // Network failure before duplicate checking must preserve the entire selection.
 await page.route('**/api/upload/check', route=>route.abort('failed'));
 await page.locator('#up-next').click();
 await page.locator('#up-next').click();
 await page.locator('#up-submit').click();
 await page.locator('#up-exif-yes').waitFor();
 assert(await page.evaluate(async () => {
   const before=st.pendingSeq;
   await Promise.all([refreshPendingGallery(),upLoadPending()]);
   return UP.busy && st.pendingSeq===before;
 }));
 await confirmExif(17);
 await page.waitForFunction(()=>!UP.busy && !$('up-result').hidden);
 assert.equal(await page.evaluate(()=>UP.files.length),17);
 assert(await page.locator('#up-submit').isDisabled());
 assert(await page.locator('#up-result-retry').isEnabled());
 await page.evaluate(()=>upLoadFolders());
 assert(await page.locator('#up-submit').isDisabled());
 await page.unroute('**/api/upload/check');
 // One failed file, sixteen successful real HTTP uploads.
 const starts=[];
 await page.route('**/api/upload/start', route=>{
   const name=route.request().postDataJSON().name; starts.push(name);
   return name==='queue-0.jpg' ? route.abort('failed') : route.continue();
 });
 await page.locator('#up-result-retry').click();
 await confirmExif(17);
 await page.waitForFunction(()=>!UP.busy && UP.done===16 && !$('up-result').hidden,null,{timeout:60000});
 assert.equal(await page.evaluate(()=>UP.done),16);
 assert.deepEqual(await page.evaluate(()=>UP.files.map(f=>f.name)),['queue-0.jpg']);
 assert.equal(await page.locator('#up-submit').textContent(),'Загрузить 1');
 assert(await page.locator('#up-submit').isDisabled());
 assert.equal(starts.length,17);
 await page.unroute('**/api/upload/start');
 const retried=[];
 await page.route('**/api/upload/start', route=>{
   retried.push(route.request().postDataJSON().name); return route.continue();
 });
 await page.locator('#up-result-retry').click();
 await confirmExif(1);
 await page.waitForFunction(()=>!UP.busy && UP.files.length===0 && !$('up-result').hidden,null,{timeout:30000});
 assert.deepEqual(retried,['queue-0.jpg']);
 assert.equal(await page.evaluate(()=>UP.files.length),0);
 assert(await page.locator('#up-result-retry').isHidden());
 await page.unroute('**/api/upload/start');
 const pending=await (await page.request.get(base+'/api/upload/list')).json();
 assert.equal(pending.items.filter(x=>x.name.startsWith('queue-')||x.name==='extra.jpg').length,17);
 await page.waitForFunction(()=>st.list.filter(p=>isPendingId(p[0])).length===17,null,{timeout:20000});
 assert.equal(await page.locator('#up-feed').count(),0);
 assert.equal(await page.evaluate(()=>st.list.length),95);
 assert(await page.evaluate(()=>st.list.filter(p=>isPendingId(p[0])).every(p=>imgUrl('s',p).includes('/api/upload/') && origUrl(p,true).endsWith('/media?dl=1'))));
 // A name/size/mtime collision alone must not hide an unconfirmed upload.
 assert(await page.evaluate(()=>{
   const row = ['abcdefgh',0,'IMG_20261121_123456.jpg',1,1,1,0];
   const base = {folders:[''],photos:[row]};
   const duplicate = {id:'duplicate',name:row[2],folder:'',mtime:1,size:1024};
   const nested = {id:'nested',name:'IMG_20261122_123456.jpg',folder:'Новая/Подпапка',mtime:2,size:1024};
   const merged=mergePending(base,[duplicate,nested]);
   return merged.photos.length===3 && merged.photos[0][0]==='upload:nested' &&
      merged.folders[merged.photos[0][1]]==='Новая/Подпапка' && merged.folders.includes('Новая') &&
      (merged.photos[0][6]&F_NAME)!==0 && base.folders.length===1;
 }));
 // The same file can be selected again after completion; duplicate checking stays active.
 await page.locator('#up-result-again').click();
 await page.locator('#up-files').setInputFiles(batch[0]);
 assert.equal(await page.evaluate(()=>UP.files.length),1);
 await page.locator('#up-next').click();
 await page.locator('#up-next').click();
 await page.locator('#up-submit').click();
 await confirmExif(1);
 await page.waitForFunction(()=>!UP.busy && !$('up-result').hidden);
 assert.equal(await page.evaluate(()=>UP.files.length),0);
 assert.match(await page.locator('#up-result-summary').textContent(),/Пропущено: 1/);
 // Cancellation while checking must keep the files for another attempt.
 await page.locator('#up-result-again').click();
 await page.locator('#up-files').setInputFiles({name:'cancel-retry.jpg',mimeType:'image/jpeg',buffer:Buffer.from('cancel')});
 let releaseCheck;
 const checkReached=new Promise(resolve=>{releaseCheck=resolve});
 let heldRoute;
 await page.route('**/api/upload/check',route=>{heldRoute=route;releaseCheck()});
 await page.locator('#up-next').click();
 await page.locator('#up-next').click();
 await page.locator('#up-submit').click();
 await confirmExif(1);
 await checkReached;
 await page.locator('#up-cancel').click();
 await heldRoute.abort('aborted');
 await page.waitForFunction(()=>!UP.busy && !$('up-result').hidden);
 assert.deepEqual(await page.evaluate(()=>UP.files.map(f=>f.name)),['cancel-retry.jpg']);
 assert(await page.locator('#up-submit').isDisabled());
 assert(await page.locator('#up-result-retry').isEnabled());
 await page.unroute('**/api/upload/check');
 await page.locator('#up-result-retry').click();
 await confirmExif(1);
 await page.waitForFunction(()=>!UP.busy && UP.files.length===0 && !$('up-result').hidden);
 assert.equal(await page.evaluate(()=>UP.done),1);
 assert.equal(await page.evaluate(()=>UP.files.length),0);
 // A real MP4 with its moov atom beyond the old 4 MiB limit.
 const fs=require('node:fs'), cp=require('node:child_process'), path=require('node:path');
 const ffmpeg=cp.execFileSync('python',['-c','from app.video import find_ffmpeg; print(find_ffmpeg(""))'],{encoding:'utf8'}).trim();
 const videoPath=path.join(output,'pending-fixture.mp4');
 cp.execFileSync(ffmpeg,['-hide_banner','-loglevel','error','-y','-f','lavfi','-i','color=c=red:s=160x120:r=10:d=2','-c:v','mpeg4',videoPath]);
 const raw=fs.readFileSync(videoPath);
 let moov=-1;
 for(let pos=0;pos+8<=raw.length;){
   const size=raw.readUInt32BE(pos);
   if(raw.toString('ascii',pos+4,pos+8)==='moov'){moov=pos;break}
   assert(size>=8);pos+=size;
 }
 assert(moov>0);
 const free=Buffer.alloc(5*1024*1024);free.writeUInt32BE(free.length,0);free.write('free',4);
 const clip=Buffer.concat([raw.subarray(0,moov),free,raw.subarray(moov)]);
 const csrf={'x-requested-with':'photocloud'};
 const started=await page.request.post(base+'/api/upload/start',{headers:csrf,data:{name:'pending-fixture.mp4',folder:'',size:clip.length,mtime:1700000000}});
 assert.equal(started.status(),200,await started.text());
 const uploadId=(await started.json()).id;
 for(let off=0;off<clip.length;off+=2*1024*1024){
   const chunk=await page.request.post(base+'/api/upload/'+uploadId+'/chunk',{headers:{...csrf,'x-upload-offset':String(off),'content-type':'application/octet-stream'},data:clip.subarray(off,off+2*1024*1024)});
   assert.equal(chunk.status(),200,await chunk.text());
 }
 const finished=await page.request.post(base+'/api/upload/'+uploadId+'/finish',{headers:csrf,data:{}});
 assert.equal(finished.status(),200,await finished.text());
 const media=await page.request.get(base+'/api/upload/'+uploadId+'/media',{headers:{range:'bytes='+ (clip.length-16) +'-'}});
 assert.equal(media.status(),206);
 assert.deepEqual(await media.body(),clip.subarray(-16));
 const thumbUrl=base+'/api/upload/'+uploadId+'/thumb';
 const thumb=await page.request.get(thumbUrl,{timeout:120000});
 assert.equal(thumb.status(),200);
 const image=await thumb.body();
 assert.equal(image.toString('ascii',8,12),'WEBP');
 const again=await page.request.get(thumbUrl);
 assert.deepEqual(await again.body(),image);
 // The upload dialog must retry a transient thumbnail failure, not leave a blank tile.
 let pendingThumbRequests=0;
 const pattern='**/api/upload/'+uploadId+'/thumb*';
 await page.route(pattern,route=>{
   pendingThumbRequests++;
   return pendingThumbRequests===1 ? route.abort('failed') : route.continue();
 });
 if (!await page.locator('#up-history').evaluate(d=>d.open)) await page.locator('#up-history summary').click();
 await page.evaluate(()=>upLoadPending());
 const pendingRow=page.locator('.up-pending-item').filter({hasText:'pending-fixture.mp4'});
 await pendingRow.locator('img').scrollIntoViewIfNeeded();
 await page.waitForFunction(()=>[...document.querySelectorAll('.up-pending-item')].some(row=>
   row.textContent.includes('pending-fixture.mp4') && row.querySelector('img')?.naturalWidth>0
   && row.querySelector('img').style.visibility==='visible'),null,{timeout:30000});
 assert(pendingThumbRequests>=2);
 await page.unroute(pattern);
 fs.unlinkSync(videoPath);
 // A real JPEG, not a byte-string pretending to be an image.
 const jpeg=fs.readFileSync(path.join(process.env.LOCAL_ROOT,'photo-000.jpg'));
 const jpgStart=await page.request.post(base+'/api/upload/start',{headers:csrf,data:{name:'regression-real.jpg',folder:'Regression',size:jpeg.length,mtime:1700000000}});
 assert.equal(jpgStart.status(),200,await jpgStart.text());
 const jpgId=(await jpgStart.json()).id, pid='upload:'+jpgId;
 const jpgChunk=await page.request.post(base+'/api/upload/'+jpgId+'/chunk',{headers:{...csrf,'x-upload-offset':'0','content-type':'application/octet-stream'},data:jpeg});
 assert.equal(jpgChunk.status(),200,await jpgChunk.text());
 const jpgFinish=await page.request.post(base+'/api/upload/'+jpgId+'/finish',{headers:csrf,data:{}});
 assert.equal(jpgFinish.status(),200,await jpgFinish.text());
 for(const kind of ['s','t','m','q','p']){
   const thumb=await page.request.get(base+'/api/upload/'+jpgId+'/thumb?kind='+kind,{timeout:120000});
   assert.equal(thumb.status(),200,'JPEG '+kind+' '+await thumb.text().then(x=>x.slice(0,100)));
   assert.equal((await thumb.body()).toString('ascii',8,12),'WEBP');
 }
 const details=await page.request.get(base+'/api/info/'+encodeURIComponent(pid));
 assert.equal(details.status(),200,await details.text());
 assert.equal((await details.json()).width,480);
 const synced=await (await page.request.get(base+'/api/upload/sync',poll)).json();
 assert(synced.known.includes(require('node:crypto').createHash('sha256').update(jpeg).digest('hex')));
 const original=await page.request.get(base+'/api/upload/'+jpgId+'/media?dl=1');
 assert.equal(original.status(),200);
 assert.deepEqual(await original.body(),jpeg);
 assert.match(original.headers()['content-disposition'],/^attachment/);
 async function post(url,data){
   const res=await page.request.post(base+url,{headers:csrf,data});
   assert.equal(res.status(),200,url+': '+await res.text());
   return res.json();
 }
 async function item(){
   return (await (await page.request.get(base+'/api/upload/list')).json()).items.find(i=>i.id===jpgId);
 }
 await post('/api/star',{ids:[pid],on:true});
 assert.equal((await item()).starred,true);
 await post('/api/hide',{ids:[pid]});
 assert.equal((await item()).hidden_here,true);
 await post('/api/unhide',{ids:[pid]});
 assert.equal((await item()).hidden_here,false);
 await post('/api/group',{ids:[pid,'upload:'+uploadId]});
 assert((await item()).group);
 await post('/api/ungroup',{ids:[pid]});
 assert.equal((await item()).group,'');
 await post('/api/upload/marks',{ids:[pid],on:true});
 assert((await item()).delete_at);
 // A web session, even admin, may mark but cannot physically discard.
 const denied=await page.request.post(base+'/api/pc/uploads/discard',{headers:csrf,data:{items:[{id:jpgId,sha:(await item()).sha}]}});
 assert.equal(denied.status(),401);
 const sourcePath=path.join(process.env.LOCAL_ROOT,'Restored','PhotoCloud-Uploads',jpgId,'regression-real.jpg');
 assert.deepEqual(fs.readFileSync(sourcePath),jpeg);
 await post('/api/upload/marks',{ids:[pid],on:false});
 assert(!(await item()).delete_at);
 await page.screenshot({path:output+'/mobile-upload.png'});
 assert.equal(errors.length,0,errors.join('\n'));console.log(JSON.stringify(results));await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
