(() => {
  const root = document.querySelector('.prototype');
  if (!root) return;

  const conceptByPath = {
    'a-developer-pro.html': 'a',
    'b-editorial-jobs.html': 'b',
    'c-native-productivity.html': 'c',
  };
  const concept = conceptByPath[location.pathname.split('/').pop()];
  if (concept) root.dataset.direction = concept;

  const concepts = {
    a: {
      title: 'A / Developer Pro',
      summary: 'Плотная рабочая среда с точной сеткой, быстрым сканированием и зелёным акцентом для активных действий.',
    },
    b: {
      title: 'B / Editorial Jobs',
      summary: 'Более человечная подача: спокойная бумажная палитра, свободное чтение и выраженная типографическая иерархия.',
    },
    c: {
      title: 'C / Native Productivity',
      summary: 'Быстрый интерфейс в духе системных приложений: знакомые паттерны, нейтральные поверхности и синий цвет действия.',
    },
  };
  const toast = root.querySelector('.prototype-toast');
  let toastTimeout;
  const announce = (message) => {
    toast.textContent = message;
    toast.classList.add('is-visible');
    clearTimeout(toastTimeout);
    toastTimeout = setTimeout(() => toast.classList.remove('is-visible'), 2100);
  };
  const setConcept = (value) => {
    root.dataset.direction = value;
    root.querySelectorAll('[data-set-direction]').forEach((button) => {
      button.classList.toggle('is-active', button.dataset.setDirection === value);
    });
    root.querySelector('.direction-name').textContent = concepts[value].title;
    root.querySelector('.direction-summary').textContent = concepts[value].summary;
    document.title = `Dev Job Radar — ${concepts[value].title}`;
  };
  setConcept(root.dataset.direction || 'a');

  root.querySelectorAll('[data-set-direction]').forEach((button) => {
    button.addEventListener('click', () => setConcept(button.dataset.setDirection));
  });

  const themeToggle = root.querySelector('.theme-toggle');
  const setTheme = (theme) => {
    root.dataset.theme = theme;
    themeToggle.querySelector('.theme-name').textContent = theme === 'dark' ? 'Тёмная тема' : 'Светлая тема';
    themeToggle.querySelector('.theme-symbol').textContent = theme === 'dark' ? '☼' : '◐';
    themeToggle.setAttribute('aria-label', theme === 'dark' ? 'Переключить на светлую тему' : 'Переключить на тёмную тему');
  };
  themeToggle.addEventListener('click', () => setTheme(root.dataset.theme === 'dark' ? 'light' : 'dark'));

  const rows = [...root.querySelectorAll('.vacancy-row')];
  const demoDetails = [
    {
      summary: 'Команда развивает интерфейс продукта и ищет разработчика для работы с клиентским приложением и общими компонентами.',
      text: [
        'Ищем Frontend-разработчика уровня Middle в команду Northstar Studio. Работаем над развитием веб-продукта и внутренней библиотекой интерфейсных компонентов.',
        'В задачах: разработка новых экранов на React и TypeScript, участие в обсуждении технических решений и поддержка существующего кода.',
        'Опыт работы с Next.js будет полезен. Формат — удалённый, команда распределена по России.',
      ],
    },
    {
      summary: 'Разработка серверных сервисов и API для продукта. Детали этого синтетического объявления приведены только для демонстрации.',
      text: [
        'Ищем Python-разработчика уровня Senior для работы над серверной частью продукта.',
        'В задачах: разработка API на FastAPI, работа с PostgreSQL и обсуждение технических решений внутри команды.',
        'Формат работы — гибридный, Москва. Компания и условия в этом примере синтетические.',
      ],
    },
    {
      summary: 'Команда ищет инженера для автоматизации проверок пользовательских сценариев. Компания в объявлении не указана.',
      text: [
        'Ищем инженера по автоматизации тестирования уровня Middle.',
        'В задачах: поддержка проверок на Playwright и Python, развитие сценариев для веб-приложения.',
        'Формат — удалённая работа. Название компании в этой вакансии не указано.',
      ],
    },
    {
      summary: 'Работа с потоками данных и внутренними инструментами обработки. Пример объявления синтетический.',
      text: [
        'Ищем Data Engineer уровня Senior для развития процессов обработки данных.',
        'В задачах: работа с SQL и Airflow, поддержка существующих задач обработки и участие в проектировании новых.',
        'Формат работы — гибридный, Берлин. Все сведения в карточке созданы для прототипа.',
      ],
    },
  ];
  const selectRow = (row) => {
    rows.forEach((item) => {
      const selected = item === row;
      item.classList.toggle('is-selected', selected);
      item.setAttribute('aria-selected', String(selected));
    });
    const company = row.querySelector('.company-line').textContent.split(' · ')[0];
    const title = row.querySelector('.vacancy-title').textContent;
    root.querySelector('.detail-company span:nth-child(2)').textContent = company;
    root.querySelector('.detail-main h2').textContent = title;
    root.querySelector('.detail-toolbar .detail-context').innerHTML = 'Вакансия <span>·</span> опубликована ' + row.querySelector('.posted').textContent;
    root.querySelector('.detail-company .company-symbol').textContent = row.querySelector('.company-symbol').textContent;
    root.querySelector('.detail-company .company-symbol').className = row.querySelector('.company-symbol').className;
    const facts = [...row.querySelectorAll('.vacancy-facts span')].map((el) => el.textContent);
    root.querySelector('.detail-facts').innerHTML = facts.map((fact) => `<span>${fact}</span>`).join('');
    const skills = [...row.querySelectorAll('.skill-line i')].map((el) => el.textContent);
    root.querySelector('.detail-skills').innerHTML = skills.map((skill) => `<span>${skill}</span>`).join('');
    const detail = demoDetails[Number(row.dataset.vacancy)];
    const description = root.querySelector('.detail-section:not(.source-text) p');
    description.textContent = detail.summary;
    root.querySelector('.source-text').querySelectorAll('p').forEach((paragraph, index) => {
      paragraph.textContent = detail.text[index];
    });
    root.querySelector('.detail-main .match-note strong').textContent = 'Frontend engineer';
    root.classList.add('details-open');
    root.querySelector('.detail-pane').scrollTop = 0;
  };
  rows.forEach((row) => row.addEventListener('click', (event) => {
    if (event.target.closest('.save-mini')) return;
    selectRow(row);
  }));

  root.querySelectorAll('.save-mini').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      button.classList.toggle('saved');
      button.textContent = button.classList.contains('saved') ? '★' : '☆';
      announce(button.classList.contains('saved') ? 'Вакансия сохранена' : 'Вакансия удалена из сохранённых');
    });
  });
  root.querySelector('.save-primary').addEventListener('click', (event) => {
    const button = event.currentTarget;
    const saved = button.classList.toggle('is-saved');
    button.querySelector('span').textContent = saved ? 'Сохранено' : 'Сохранить вакансию';
    button.firstChild.textContent = saved ? '★ ' : '☆ ';
    announce(saved ? 'Вакансия сохранена' : 'Вакансия удалена из сохранённых');
  });
  root.querySelectorAll('.source-primary,.source-inline').forEach((button) => {
    button.addEventListener('click', () => announce('Ссылка на оригинальную публикацию не входит в демо'));
  });
  root.querySelector('.detail-toolbar .icon-action:last-child').addEventListener('click', () => root.classList.remove('details-open'));
  root.querySelector('.detail-toolbar .icon-action:first-child').addEventListener('click', () => announce('Ссылка на вакансию скопирована в демонстрации'));
  root.querySelector('.filter-trigger').addEventListener('click', () => announce('Фильтры этой ленты: формат, регион и язык'));
  root.querySelector('.load-more').addEventListener('click', () => announce('В рабочем приложении здесь загрузится следующая страница'));
  root.querySelectorAll('.side-link,.mobile-nav button,.profile-switch,.clear-filters,.filter-chip button,.period-tabs button').forEach((button) => {
    button.addEventListener('click', () => {
      if (button.matches('.side-link,.mobile-nav button,.profile-switch')) announce('Демонстрация показывает сценарий ленты и вакансии');
      if (button.matches('.clear-filters')) announce('Временные фильтры очищены в демонстрации');
      if (button.matches('.filter-chip button')) button.closest('.filter-chip').remove();
      if (button.closest('.period-tabs')) {
        root.querySelectorAll('.period-tabs button').forEach((item) => item.classList.toggle('selected', item === button));
      }
    });
  });

  window.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') root.classList.remove('details-open');
    if (event.target.matches('input,textarea,select,[contenteditable=true]')) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const current = Math.max(0, rows.findIndex((row) => row.classList.contains('is-selected')));
      const next = (current + (event.key === 'ArrowDown' ? 1 : rows.length - 1)) % rows.length;
      selectRow(rows[next]);
    }
    if (event.key === 'Enter' && document.activeElement.classList.contains('vacancy-row')) {
      selectRow(document.activeElement);
    }
  });
})();
