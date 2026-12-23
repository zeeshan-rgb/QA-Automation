"""The web pages of the mock: class names, ids and nesting copied from a real Polarion 2606 (Work Item page, '+' menu, document editor).

Special Work Items: AD-1 normal; AD-2 a Test Case without '+' and without the link table; AD-3 its menu does not close by itself;
AD-7 another page layout; AD-8 the page sends a save request on its own; every other id does not exist.
"""
PORTAL = r"""<!DOCTYPE html><html><head><title>Polarion</title><style>.pop{position:absolute;background:#fff;border:1px solid #888} td{padding:2px 8px}</style></head>
<body><div id="gwt-debug-polarion-PortalBase-BasePanelPageContainer"><div class="userLabel">Mock Admin</div>
<button id="save" onclick="rpc('com.polarion.alm.tracker.web.internal.shared.FormSaveRequest/123')">Save</button>
<div class="polarion-WarningMessage">License will expire in 9 days.</div>
<div class="polarion-content-container" id="c">Loading...</div></div><script>
const rpc = name => fetch('/polarion/gwt/com.polarion.UI/UniversalService', {method: 'POST', body:
  '7|2|9|http://mock/|AB|com.google.gwt.user.client.rpc.XsrfToken/1|T|com.polarion.alm.shared.UniversalService|initialize|com.polarion.alm.shared.CanBeInitializedOnServer|' + name + '|1|'}).catch(() => 0);
const L = (id, role, title) => `<div><a href="/polarion/#/project/acme_demo/workitem?id=${id}"><span title="${role}: ${id} - ${title}"><span>${id}</span></span></a></div>`;
const PLUS = side => `<img class="plus" data-side="${side}" width="12" height="12" src="/polarion/ria/images/actions/create_link.gif?buildId=1" title="Add">`;
const F = (id, label, value) => `<tr><td class="polarion-NameCell" id="LABEL_${id}"><span>${label}:</span></td><td id="FIELD_${id}">${value}</td></tr>`;
const PANEL = (id, title, body) => `<div><div class="polarion-JSPreviewPanelTitleClick"><table><tr><td class="polarion-JSPreviewPanel-TitleTd">${title}</td></tr></table></div>`
  + `<table class="polarion-JSPreviewPanel-PanelFixed"><tr><td id="FIELD_${id}">${body}</td></tr></table></div>`;
const ROW = (role, id, title) => `<tr class="polarion-LinkedWorkItems-DataRow"><td></td><td><span class="polarion-JSEnumOption">${role}</span></td><td><a href="#/project/acme_demo/workitem?id=${id}"><span>${id}</span>-<span>${title}</span></a></td></tr>`;
const MENUS = {above: ['Is Derived From Existing Business Process', 'Parent Requirement'], below: ['Child Requirement', 'Verified by Test Case']};
let stuck = false;
function item(id) {
  const plain = id === 'AD-2', type = plain ? 'Test Case' : 'Requirement'; stuck = id === 'AD-3';
  document.title = `${id} - Mock item < acme_demo`;
  c.innerHTML = `<div class="polarion-WorkItem-TitleSection"><table><tr><td><span id="WorkItemPreview_header">${plain ? '' : L('AD-10', 'is derived from', 'Process') + PLUS('above')}</span></td></tr></table>
    <table><tr><td class="polarion-WorkItem-Title">${id} - Mock item</td></tr><tr><td>${plain ? '' : L('AD-11', 'verified by', 'Test') + PLUS('below')}</td></tr></table></div>
    <table>${F('type', 'Type', type)}${F('severity', 'Severity', 'Must Have')}${F('status', 'Status', 'Open')}</table>`
    + PANEL('comments', 'Comments', '<input type="text">') + (plain ? '' : PANEL('linkedWorkItems', 'Linked Work Items', '<table>' + ROW('is derived from', 'AD-10', 'Process') + ROW('verified by', 'AD-11', 'Test') + '</table>'));
  document.querySelectorAll('.plus').forEach(p => p.addEventListener('click', e => { e.stopPropagation(); open(p); }));
  if (id === 'AD-8') rpc('com.polarion.alm.tracker.web.internal.shared.FormSaveRequest/123');
}
function open(p) {
  const d = document.createElement('div'); d.className = 'pop'; const r = p.getBoundingClientRect(); d.style.left = r.x + 'px'; d.style.top = (r.y + 14) + 'px';
  d.innerHTML = '<table>' + MENUS[p.dataset.side].map(x => `<tr class="polarion-ContextMenuItem-Css"><td class="polarion-ContextMenuItem-Content">${x}</td></tr>`).join('') + '</table>';
  d.addEventListener('click', () => rpc('com.polarion.alm.tracker.web.internal.shared.CreateFormSaveRequest/123')); document.body.appendChild(d);
}
document.addEventListener('click', () => { if (!stuck) document.querySelectorAll('.pop').forEach(p => p.remove()); });
function doc(name) {
  document.title = `${name} < Documents & Pages < acme_demo`;
  c.innerHTML = '<iframe class="polarion-dle-RichTextArea" id="gwt-debug-polarion-DLE-area-debug-id" width="600" height="200"></iframe><table id="gwt-debug-polarion-dle-Sidebar-Section-Fields">'
    + F('status', 'Status', '<input type="text" value="Draft">') + '</table>';
  const d = c.querySelector('iframe').contentDocument; d.open(); d.write(`<body contenteditable="true"><h1 id="polarion_wiki macro name=module-workitem;params=id=AD-20" title="Heading: AD-20">${name}</h1>`
    + '<div id="polarion_wiki macro name=module-workitem;params=id=AD-1" title="Requirement: AD-1">AD-1 - Mock item</div></body>'); d.close();
}
function route() {
  const h = decodeURIComponent(location.hash), i = /workitem\?id=([^&]+)/.exec(h), w = /\/wiki\/(?:[^/]+\/)?([^/?]+)$/.exec(h);
  rpc('com.polarion.alm.tracker.web.internal.shared.LoadWorkItemRequest/330');
  if (w) return doc(w[1]);
  if (!i) { document.title = 'Home'; c.innerHTML = 'Home'; return; }
  if (i[1] === 'AD-7') { document.title = 'AD-7 - Mock item'; c.innerHTML = '<div class="new-layout">AD-7 in another layout</div>'; return; }
  if (['AD-1', 'AD-2', 'AD-3', 'AD-8'].includes(i[1])) return item(i[1]);
  document.title = 'Unknown path < acme_demo'; c.innerHTML = 'Work Item does not exist, or you do not have permission to view it.';
}
setTimeout(route, 150);
</script></body></html>"""
