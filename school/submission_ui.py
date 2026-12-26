"""Dialog attached to the existing post forwarding page."""
SCRIPT = r"""
(() => {
 const path='/api/qq-submission';
 document.addEventListener('click',async ev=>{
   const launch=ev.target.closest('[data-forward-channel]');
   if (!launch || launch.disabled) return;
   const dlg=document.getElementById('dialog');
   if(dlg.open) return;
   launch.disabled=true;
   dlg.innerHTML='<section class="local-import" data-submission-panel>'+
     '<header class="ui-dialog-head"><h2>投稿到 QQ 频道</h2><button type="button" class="secondary mini" data-close aria-label="关闭">×</button></header>'+
     '<p class="muted" data-tip>正在读取本圈已保存的帖子…</p>'+
     '<label class="manual-field" hidden data-picker>本圈帖子<select aria-label="本圈帖子"></select></label>'+
     '<textarea rows="6" readonly aria-label="投稿预览" hidden></textarea>'+
     '<p role="status" aria-live="polite"></p>'+
     '<footer class="actions"><button type="button" class="secondary" data-copy-post hidden>复制稿件</button>'+
     '<button type="button" data-submit-post hidden>确认投稿</button></footer></section>';
   const panel=dlg.querySelector('[data-submission-panel]');
   panel.querySelector('[data-close]').onclick=()=>dlg.close();
   dlg.showModal();
   const tip=panel.querySelector('[data-tip]'),status=panel.querySelector('[role=status]');
   const picker=panel.querySelector('[data-picker]'), select=panel.querySelector('select');
   const preview=panel.querySelector('textarea'), copy=panel.querySelector('[data-copy-post]'), send=panel.querySelector('[data-submit-post]');
   const show=(node,yes)=>{node.hidden=!yes; if(yes)node.style.removeProperty('display');else node.style.setProperty('display','none','important')};
   [picker,preview,copy,send].forEach(el=>show(el,false));
   try {
     const state=await api(path,{action:'status'});
     if(!panel.isConnected || !dlg.open)return;
     if(!state.posts.length){
       tip.textContent='本圈还没有可投稿的帖子。请先授权本圈管理员，使用本圈已有的帖子采集功能。此处不会主动抓取。';
       return;
     }
     tip.textContent=state.connected?'确认后，接稿端可以读取所选正文、原帖链接和配图。请先确认有权转载。':'本部署未配置频道接稿端。可以复制稿件，在 QQ 频道手动投稿。';
     state.posts.forEach((p,i)=>select.add(new Option(p.content.slice(0,48),String(i))));
     [picker,preview,copy].forEach(el=>show(el,true));
     function render(){
       const p=state.posts[select.selectedIndex];
       preview.value=[p.content,p.url,...p.images.map(img=>img.url)].join('\n\n');
       status.textContent=p.selected?'已交给接稿端读取，不代表频道已发布。':(state.connected&&!state.authorized?'请先授权本圈管理员。':'');
       show(send,p.selected||(state.connected&&state.authorized));
       send.textContent=p.selected?'撤回待取稿件':'确认投稿';
     }
     select.onchange=render;
     copy.onclick=async()=>{
       try{await navigator.clipboard.writeText(preview.value);status.textContent='已复制，请前往 QQ 频道投稿。'}
       catch{preview.focus();preview.select();status.textContent='已选中稿件，请手动复制。'}
     };
     send.onclick=async()=>{
       const p=state.posts[select.selectedIndex], withdraw=p.selected;
       send.disabled=select.disabled=true;
       try{
         const result=await api(path,withdraw?{action:'withdraw',feed:p.id}:
           {action:'submit',feed:p.id,confirmed:true,content:p.content,images:p.images});
         p.selected=result.selected;
         render();
         if(withdraw)status.textContent='已停止提供该稿件。已被接收的副本请联系接稿方处理。';
       }catch(e){status.textContent=e.message}
       finally{send.disabled=select.disabled=false}
     };
     render();
   }catch(e){tip.textContent=e.message}
   finally{launch.disabled=false}
 });
})();
"""
