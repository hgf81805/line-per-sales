self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));

function notificationPath(path){
  if(path==='/#official-line')return path;
  if(path==='/'||path==='/#direct-line')return '/#direct-line';
  return '/pipeline.html#today-agenda';
}

const lineNotifications = {
  '/#official-line': {
    title:'🏢',
    body:'公式LINEの受信箱を確認してください。',
    tag:'official-line-new-message',
  },
  '/#direct-line': {
    title:'💬',
    body:'1対1・グループLINEのトークを確認してください。',
    tag:'line-new-message',
  },
};

self.addEventListener('push', event=>{
  let payload={};
  try{payload=event.data.json();}catch{}
  const path=notificationPath(payload.path);
  const notification=lineNotifications[path];
  const sender=typeof payload.sender==='string'?payload.sender.trim():'';
  const senderInTitle=path==='/#direct-line'&&payload.chatType!=='group'&&Boolean(sender);
  let title=notification?.title||'つながる営業';
  let tag=notification?.tag||'line-sales-followup';
  if(path==='/#direct-line'&&payload.chatType==='group'){
    const group=typeof payload.group==='string'?payload.group.trim():'';
    title=group?'👥 '+group:'👥 新着メッセージ';
    tag='line-group-new-message';
  }else if(senderInTitle){
    title='💬 '+sender;
  }
  const preview=typeof payload.preview==='string'?payload.preview.trim():'';
  let body=notification?.body||payload.body||'営業フォローを確認してください。';
  if(notification&&preview)body=sender&&!senderInTitle?sender+'：'+preview:preview;
  else if(senderInTitle)body='メッセージが届きました。';
  else if(notification&&sender)body=sender+'さんからメッセージが届きました。';
  event.waitUntil(self.registration.showNotification(title,{
    body,
    icon:'/apple-touch-icon.png',
    tag,
    data:{path}
  }));
});

self.addEventListener('notificationclick',event=>{
  event.notification.close();
  const target=new URL(notificationPath(event.notification.data?.path),self.location.origin);
  event.waitUntil((async()=>{
    const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
    const match=windows.find(client=>new URL(client.url).origin===target.origin);
    if(match){
      try{const opened=await match.navigate(target.href);if(opened){await opened.focus();return;}}catch{}
    }
    await self.clients.openWindow(target.href);
  })());
});
