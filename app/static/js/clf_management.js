(() => {
  'use strict';
  const root = document.querySelector('.cm-page');
  if (!root) return;
  const formPanel = root.querySelector('#cm-form');
  root.querySelectorAll('[data-open-form]').forEach(btn => btn.addEventListener('click', () => {
    if (!formPanel) return; formPanel.open = true; formPanel.scrollIntoView({block:'nearest',behavior:'smooth'});
    const field = formPanel.querySelector('input:not([type=hidden]),select'); if(field) field.focus({preventScroll:true});
  }));
  root.querySelectorAll('[data-close-form]').forEach(btn=>btn.addEventListener('click',()=>{if(formPanel) formPanel.open=false;}));
  root.querySelectorAll('select[data-registered]').forEach(select=>{
    const date=select.form.querySelector('[name=registration_date]');
    if(!date)return;
    const sync=()=>{date.required=select.value==='yes';date.disabled=select.value!=='yes';};
    select.addEventListener('change',sync);sync();
  });
  root.querySelectorAll('[data-table]').forEach(table=>{
    const rows=Array.from(table.querySelectorAll('[data-row]'));
    const search=table.querySelector('[data-search]'), filters=Array.from(table.querySelectorAll('[data-filter]'));
    const size=table.querySelector('[data-size]'),prev=table.querySelector('[data-prev]'),next=table.querySelector('[data-next]');
    let page=1;
    const index=rows.map(row=>({row,text:(row.textContent+' '+(row.dataset.searchExtra||'')).toLowerCase()}));
    function render(){
      const term=search.value.trim().toLowerCase(), per=Number(size.value)||10;
      const found=index.filter(item=>item.text.includes(term)&&filters.every(f=>!f.value||item.row.dataset[f.dataset.filter]===f.value));
      const pages=Math.max(1,Math.ceil(found.length/per));page=Math.max(1,Math.min(page,pages));
      rows.forEach(r=>r.hidden=true);
      const start=(page-1)*per;
      found.slice(start,start+per).forEach((item,i)=>{item.row.hidden=false;item.row.querySelector('[data-number]').textContent=start+i+1;});
      table.querySelector('[data-empty]').hidden=found.length>0;
      table.querySelector('[data-count]').textContent=`Showing ${found.length?start+1:0}–${Math.min(start+per,found.length)} of ${found.length}${found.length!==rows.length?' matching · '+rows.length+' total':''}`;
      table.querySelector('[data-page]').textContent=`Page ${page} of ${pages}`;prev.disabled=page===1;next.disabled=page===pages;
    }
    search.addEventListener('input',()=>{page=1;render();});[size,...filters].forEach(el=>el.addEventListener('change',()=>{page=1;render();}));
    prev.addEventListener('click',()=>{page--;render();});next.addEventListener('click',()=>{page++;render();});render();
  });
  root.querySelectorAll('[data-dialog]').forEach(btn=>btn.addEventListener('click',()=>{const dialog=document.getElementById(btn.dataset.dialog);if(dialog&&dialog.showModal)dialog.showModal();}));
  root.querySelectorAll('[data-close-dialog]').forEach(btn=>btn.addEventListener('click',()=>btn.closest('dialog').close()));
  root.querySelectorAll('form[data-confirm]').forEach(form=>form.addEventListener('submit',event=>{if(!window.confirm(form.dataset.confirm))event.preventDefault();}));
  root.querySelectorAll('[data-reveal]').forEach(btn=>btn.addEventListener('click',()=>{const form=btn.closest('form'),input=form.querySelector('[name=new_password]'),show=input.type==='password';input.type=show?'text':'password';form.querySelector('[name=confirm_password]').type=input.type;btn.setAttribute('aria-label',show?'Hide password':'Show password');btn.setAttribute('aria-pressed',String(show));}));
})();
