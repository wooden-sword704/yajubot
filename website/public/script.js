document.addEventListener('DOMContentLoaded', () => {
  const inviteBtn = document.getElementById('invite-btn');
  if (inviteBtn) {
    inviteBtn.addEventListener('click', () => {
      alert('ボットの一般公開は中止されたゾ。蓮さんすいません！');
    });
  }
});
