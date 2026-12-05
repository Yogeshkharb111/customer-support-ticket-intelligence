const questionForm = document.getElementById('question-form');
const submit = questionForm.querySelector('button[type="submit"]');
const statusMessage = document.getElementById('question-status');

questionForm.addEventListener('submit', (event) => {
  if (submit.disabled) {
    event.preventDefault();
    return;
  }
  submit.disabled = true;
  statusMessage.textContent = 'Checking your question…';
});

window.addEventListener('pageshow', (event) => {
  submit.disabled = false;
  statusMessage.textContent = '';
  if (!event.persisted) document.getElementById('question-result')?.focus();
});
