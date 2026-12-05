document.addEventListener('DOMContentLoaded', () => {
  const inviteBtn = document.getElementById('invite-btn');
  if (inviteBtn) {
    inviteBtn.addEventListener('click', () => {
      alert('ボットの一般公開は中止されたゾ。蓮さんすいません！');
    });
  }

  const zoomableImages = document.querySelectorAll('.guide-screenshot img');
  if (zoomableImages.length > 0) {
    const lightbox = document.createElement('div');
    lightbox.className = 'image-lightbox';
    lightbox.setAttribute('role', 'dialog');
    lightbox.setAttribute('aria-modal', 'true');

    const zoomedImg = document.createElement('img');
    const caption = document.createElement('div');
    caption.className = 'image-lightbox-caption';

    lightbox.appendChild(zoomedImg);
    lightbox.appendChild(caption);
    document.body.appendChild(lightbox);

    const closeLightbox = () => {
      lightbox.classList.remove('is-open');
      zoomedImg.removeAttribute('src');
      zoomedImg.alt = '';
      caption.textContent = '';
    };

    zoomableImages.forEach((img) => {
      img.addEventListener('click', () => {
        if (img.closest('.guide-screenshot')?.classList.contains('is-missing')) {
          return;
        }
        zoomedImg.src = img.currentSrc || img.src;
        zoomedImg.alt = img.alt || '';
        const figCaption = img.closest('.guide-screenshot')?.querySelector('figcaption');
        caption.textContent = figCaption ? figCaption.textContent : '';
        lightbox.classList.add('is-open');
      });
    });

    zoomedImg.addEventListener('click', (e) => {
      e.stopPropagation();
    });

    lightbox.addEventListener('click', closeLightbox);

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && lightbox.classList.contains('is-open')) {
        closeLightbox();
      }
    });
  }
});
