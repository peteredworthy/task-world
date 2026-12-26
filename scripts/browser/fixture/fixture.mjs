const input = document.querySelector('input');
input.addEventListener('input', () => {
  document.querySelector('output').textContent = 'Read ' + input.value;
});
