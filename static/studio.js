    let currentView = 'HOME';
    let activeCreator = null;
    let chartInstance = null;
    let selectedClip = null;
    let currentParsedSubtitles = [];
    let isLooping = false;
    let allClipsData = [];
    let allCreatorsData = [];

    function initChart() {
      const canvas = document.getElementById('chatChart');
      if (!canvas) return;
      const ctx = canvas.getContext('2d');
      chartInstance = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: [],
          datasets: [
            {
              type: 'bar',
              label: 'Messages',
              data: [],
              backgroundColor: 'rgba(255, 255, 255, 0.85)',
              borderColor: 'rgba(255, 255, 255, 1)',
              borderWidth: 1,
              borderRadius: 4,
              order: 2
            },
            {
              type: 'line',
              label: '3m Median',
              data: [],
              borderColor: 'rgba(212, 212, 216, 0.9)',
              borderWidth: 2,
              pointRadius: 0,
              fill: false,
              tension: 0.1,
              order: 1
            },
            {
              type: 'line',
              label: 'Threshold',
              data: [],
              borderColor: 'rgba(255, 255, 255, 0.45)',
              borderWidth: 2,
              borderDash: [5, 5],
              pointRadius: 0,
              fill: false,
              tension: 0.1,
              order: 0
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            x: {
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#a1a1aa', font: { size: 10 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 12 }
            },
            y: {
              beginAtZero: true,
              suggestedMax: 8,
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#a1a1aa', font: { size: 10 }, precision: 0 }
            }
          },
          plugins: { legend: { display: false } }
        }
      });
    }

    // View Routing: 'HOME' | 'STREAMER' | 'ALL'
    function switchView(viewName, creatorData = null) {
      if (currentView === 'STREAMER' && viewName !== 'STREAMER') {
        document.getElementById('stream-frame').removeAttribute('src');
        document.getElementById('clip-player').pause();
      }
      currentView = viewName;
      if (viewName !== 'STREAMER') {
        const zone = document.getElementById(viewName === 'ALL' ? 'all-drop-zone' : 'drop-zone');
        zone.append(document.getElementById('options-drawer'));
        zone.parentElement.insertBefore(document.getElementById('active-jobs-bar'), zone.nextSibling);
      }
      if (viewName === 'HOME') activeCreator = null;
      lastCreators = '';
      const homeView = document.getElementById('view-home');
      const streamerView = document.getElementById('view-streamer');
      const homeBtn = document.getElementById('nav-btn-home');
      const allBtn = document.getElementById('nav-btn-all');

      const activeBtnClass = "w-full bg-gradient-to-r from-white via-neutral-100 to-neutral-200 text-black font-extrabold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm shadow-[0_0_20px_rgba(255,255,255,0.2)] transition cursor-pointer";
      const inactiveBtnClass = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-2.5 rounded-2xl flex items-center justify-between text-sm transition cursor-pointer border border-white/[0.06] hover:border-white/10";

      if (viewName === 'HOME') {
        homeView.classList.remove('hidden');
        streamerView.classList.add('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = activeBtnClass;
        allBtn.className = inactiveBtnClass;
      } else if (viewName === 'STREAMER') {
        homeView.classList.add('hidden');
        streamerView.classList.remove('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm transition cursor-pointer border border-white/[0.06]";
        allBtn.className = inactiveBtnClass;

        if (creatorData) {
          setupStreamerProfile(creatorData);
        }
        if (!chartInstance) initChart();
      } else if (viewName === 'ALL') {
        homeView.classList.add('hidden');
        streamerView.classList.add('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        const allVideosView = document.getElementById('view-all-videos');
        if (allVideosView) allVideosView.classList.remove('hidden');

        homeBtn.className = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm transition cursor-pointer border border-white/[0.06]";
        allBtn.className = "w-full bg-gradient-to-r from-white via-neutral-100 to-neutral-200 text-black font-extrabold px-4 py-2.5 rounded-2xl flex items-center justify-between text-sm transition cursor-pointer shadow-[0_0_20px_rgba(255,255,255,0.2)]";
        activeCreator = 'ALL';
        renderAllVideosView();
      }
    }

    function setupStreamerProfile(c) {
      if (activeCreator !== c.name) resetPreview();
      activeCreator = c.name;
      document.getElementById('btn-streamer-start').disabled = c.platform === 'upload';

      document.getElementById('streamer-name-header').textContent = c.name;
      const liveBadge = document.getElementById('streamer-live-badge');
      if (liveBadge) {
        if (c.is_live) liveBadge.classList.remove('hidden');
        else liveBadge.classList.add('hidden');
      }
      document.getElementById('streamer-avatar-header').src = c.avatar || `/static/avatars/default.svg`;
      document.getElementById('streamer-platform-header').textContent = (c.platform || 'TWITCH').toUpperCase();
      document.getElementById('streamer-url-header').textContent = c.handle || c.name;
      document.getElementById('current-creator-filter-label').textContent = `${c.name} Clips`;

      const target = c.youtube_video_id ? 'https://youtu.be/' + c.youtube_video_id : c.handle || c.name;
      updatePlayerEmbed(c.platform === 'upload' ? '' : target);
      renderClipsList();

      postAction('/api/creators/select', { name: c.name }).then(pollStatus).catch(reportError);
    }

    function reportError(error) {
      showToast(error.message || 'Studio request failed.', 'error');
    }

    async function postAction(url, body) {
      const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      const result = await response.json();
      if (!response.ok || result.status === 'error') {
        const detail = Array.isArray(result.detail) ? result.detail[0]?.msg : result.detail;
        throw new Error(detail || result.message || 'Studio request failed.');
      }
      return result;
    }

    function startFromForm(view) {
      const target = document.getElementById(view + '-input-link').value.trim()
        || document.getElementById(view + '-select-creator').value;
      if (!target) return showToast('Enter a stream link or choose a saved creator.', 'warning');
      return startStreamerWatcher(target);
    }

    let starting = false;
    async function startStreamerWatcher(target = activeCreator) {
      if (starting) return;
      const minimum = document.getElementById('home-opt-min');
      if (!minimum.checkValidity() || !minimum.value) {
        document.getElementById('options-drawer').classList.remove('hidden');
        minimum.reportValidity();
        return showToast('Minimum chat count must be an integer between 1 and 100.', 'warning');
      }
      starting = true;
      const buttons = document.querySelectorAll('[data-start]');
      buttons.forEach(button => button.disabled = true);
      const origin = currentView;
      const previous = activeCreator;
      try {
        const result = await postAction('/api/start', {
          target,
          min_messages: minimum.valueAsNumber,
          quality: document.getElementById('home-opt-quality').value,
          whisper_model: document.getElementById('home-opt-model').value,
          layout: document.getElementById('home-opt-layout').value
        });
        if (currentView === origin && activeCreator === previous) switchView('STREAMER', result.creator);
        showToast(result.message, 'info');
        pollStatus();
      } catch (error) {
        reportError(error);
      } finally {
        starting = false;
        buttons.forEach(button => button.disabled = false);
      }
    }

    async function recordingAction(path, button) {
      if (button.disabled) return;
      button.disabled = true;
      try {
        const result = await postAction('/api/' + path, {target: activeCreator});
        showToast(result.message, 'info');
        await pollStatus();
      } catch (error) {
        reportError(error);
      } finally {
        button.disabled = false;
      }
    }

    // Video File Upload Support (Drag & Drop or File Picker)
    async function handleFileUpload(event) {
      const files = Array.from(event.target.files);
      event.target.value = "";
      await uploadBatch(files);
    }

    async function uploadBatch(files) {
      if (files.length > 6) return showToast("Select up to six videos per batch.", "warning");
      for (const file of files) await uploadVideoFile(file);
    }

    async function uploadVideoFile(file) {
      if (!file.size || file.size > 250 * 1024 * 1024) {
        showToast("Choose a non-empty video up to 250 MB.", "warning");
        return;
      }
      const selectId = currentView === 'ALL' ? 'all-select-creator' : 'home-select-creator';
      const selected = document.getElementById(selectId).value;
      const creator = selected || 'uploads';
      const model = document.getElementById('home-opt-model').value || "tiny";
      const layout = document.getElementById('home-opt-layout')?.value || "blur";
      
      const formData = new FormData();
      formData.append("file", file);
      formData.append("creator", creator);
      formData.append("whisper_model", model);
      formData.append("layout", layout);
      formData.append("highlight", document.getElementById('audio-highlight').checked);
      formData.append("face_crop", document.getElementById('face-crop').checked);

      showToast(`Uploading '${file.name}' to '${creator}' for 9:16 vertical conversion...`, "info");

      try {
        const res = await fetch('/api/upload-video', {
          method: 'POST',
          body: formData
        });
        const data = await res.json();
        if (res.ok) {
          showToast(`Upload queued for '${creator}'!`, "success");
          // Stay with the visible queue while conversion runs.
          pollStatus();
        } else {
          showToast(`Upload error: ${data.detail || 'Failed'}`, "error");
        }
      } catch (err) {
        showToast("Upload network error: " + err, "error");
      }
    }

    // Drag and Drop handling on Home Card
    for (const dropZone of document.querySelectorAll('#drop-zone, #all-drop-zone')) {
      ['dragenter', 'dragover'].forEach(name => {
        dropZone.addEventListener(name, (e) => { e.preventDefault(); dropZone.classList.add('ring-2', 'ring-indigo-400/70', 'bg-indigo-500/10'); });
      });
      ['dragleave', 'drop'].forEach(name => {
        dropZone.addEventListener(name, (e) => { e.preventDefault(); dropZone.classList.remove('ring-2', 'ring-indigo-400/70', 'bg-indigo-500/10'); });
      });
      dropZone.addEventListener('drop', (e) => {
        const dt = e.dataTransfer;
        const files = dt.files;
        uploadBatch(Array.from(files));
      });
    }

    function toggleOptionsDrawer() {
      const drawer = document.getElementById('options-drawer');
      drawer.classList.toggle('hidden');
    }

    let polling = false;
    let refreshPending = false;
    async function pollStatus() {
      if (document.hidden) return;
      if (polling) {
        refreshPending = true;
        return;
      }
      polling = true;
      const connection = document.getElementById('connection');
      try {
        const res = await fetch('/api/status', {signal: AbortSignal.timeout(12000)});
        if (!res.ok) throw new Error('Studio unavailable');
        updateUI(await res.json());
        connection.textContent = 'Connected';
        connection.dataset.online = 'true';
      } catch (err) {
        connection.textContent = 'Reconnecting…';
        connection.dataset.online = 'false';
        console.error("Status poll error:", err);
      } finally {
        polling = false;
        if (refreshPending) {
          refreshPending = false;
          pollStatus();
        }
      }
    }
    document.addEventListener('visibilitychange', pollStatus);

    function renderJobsBar(jobs) {
      const bar = document.getElementById('active-jobs-bar');
      const list = document.getElementById('active-jobs-list');
      const countEl = document.getElementById('active-jobs-count');
      if (!bar || !list) return;
      if (!jobs || jobs.length === 0) {
        bar.classList.add('hidden');
        return;
      }
      bar.classList.remove('hidden');
      const activeCount = jobs.filter(j => j.status === 'queued' || j.status === 'running').length;
      if (countEl) countEl.textContent = activeCount > 0 ? `${activeCount} running` : jobs.some(j => j.status === 'error') ? 'Check errors' : jobs.some(j => j.status === 'warning') ? 'Check warnings' : 'Completed';
      list.innerHTML = jobs.map(j => {
        const badgeColor = j.status === 'warning' ? 'text-amber-300 border-amber-400' : j.status === 'error'
          ? 'text-rose-400 bg-rose-500/10 border-rose-500/30'
          : (j.status === 'done'
            ? 'text-emerald-400 bg-emerald-500/10 border-emerald-500/30'
            : 'text-indigo-300 bg-indigo-500/10 border-indigo-500/30');
        const fillColor = j.status === 'error' ? 'bg-rose-500' : (j.status === 'done' ? 'bg-emerald-500' : 'bg-indigo-500');
        return `
          <div class="space-y-1">
            <div class="flex items-center justify-between text-xs gap-2">
              <span class="font-medium text-white truncate">${escapeHtml(j.label)}</span>
              <div class="flex items-center gap-2 shrink-0">
                <span class="text-[10px] text-neutral-400 font-mono">${escapeHtml(j.message || '')}</span>
                <span class="text-[9px] font-mono px-1.5 py-0.5 rounded border uppercase ${badgeColor}">${escapeHtml(j.status)} ${j.progress}%</span>
              </div>
            </div>
            <div class="w-full h-1.5 rounded-full bg-white/10 overflow-hidden">
              <div class="h-full ${fillColor} transition-all duration-300" style="width: ${Number(j.progress) || 0}%"></div>
            </div>
          </div>
        `;
      }).join('');
    }

    let pendingStart = false;
    async function scheduleStart() {
      const at = document.getElementById('record-at').valueAsNumber;
      const view = currentView === 'ALL' ? 'all' : 'home';
      const target = document.getElementById(view + '-input-link').value.trim()
        || document.getElementById(view + '-select-creator').value;
      if (!pendingStart && (!target || !Number.isFinite(at))) {
        return showToast('Choose a channel and a local start time.', 'warning');
      }
      try {
        const result = pendingStart ? await postAction('/api/schedule/cancel', {}) :
          await postAction('/api/schedule', {
            at: new Date(document.getElementById('record-at').value).getTime() / 1000, target,
            min_messages: document.getElementById('home-opt-min').valueAsNumber,
            quality: document.getElementById('home-opt-quality').value,
            whisper_model: document.getElementById('home-opt-model').value,
            layout: document.getElementById('home-opt-layout').value
          });
        showToast(result.message, 'info');
        pollStatus();
      } catch (error) { reportError(error); }
    }
    function updateUI(data) {
      pendingStart = Boolean(data.scheduled);
      document.getElementById('record-at').hidden = pendingStart;
      document.getElementById('schedule-start').textContent = pendingStart ? 'Cancel start' : 'Schedule start';
      document.getElementById('scheduled-note').textContent = pendingStart ?
        data.scheduled.target + ' · ' + new Date(data.scheduled.at * 1000).toLocaleString() :
        'One start per workspace. Keep the server running.';
      allClipsData = data.clips || [];
      allCreatorsData = data.creators || [];
      const sessions = data.sessions || [];
      const changed = currentView === 'ALL' && JSON.stringify(sessions) !== JSON.stringify(allSessionsData);
      allSessionsData = sessions;
      if (changed) renderAllVideosView();

      // 1. Home stats update
      document.getElementById('stat-recording').textContent = data.recording_count !== undefined ? data.recording_count : (data.is_running ? "1" : "0");
      document.getElementById('stat-clips-today').textContent = allClipsData.length;
      document.getElementById('home-creator-count').textContent = allCreatorsData.length;
      document.getElementById('all-videos-count-badge').textContent = allSessionsData.length;
      const trashBadge = document.getElementById('trash-count-badge');
      if (trashBadge && data.trash_count !== undefined) {
        trashBadge.textContent = data.trash_count;
      }

      // Gemini & Local AI Indicator update
      if (data.ai_active_label) {
        updateAISummaryBadges(data.ai_provider, data.ai_active_label, data.gemini_configured);
      }

      // Background Job Queue Progress Bar
      document.getElementById('job-total').textContent = (data.jobs || []).filter(j => ['queued', 'running'].includes(j.status)).length;
      renderJobsBar(data.jobs || []);

      // 2. Streamer header state
      const streamerPill = document.getElementById('streamer-status-pill');
      const btnStart = document.getElementById('btn-streamer-start');
      const btnStop = document.getElementById('btn-streamer-stop');
      const timer = document.getElementById('elapsed-timer');
      const liveDot = document.getElementById('player-live-dot');

      const curCreatorObj = allCreatorsData.find(c => c.name.toLowerCase() === (activeCreator || '').toLowerCase());
      const isCurRecording = Boolean(curCreatorObj?.is_recording);
      const elapsed = curCreatorObj?.elapsed_seconds || 0;
      for (const id of ['btn-custom-rec-start', 'btn-manual-clip-streamer']) {
        document.getElementById(id).disabled = !isCurRecording || curCreatorObj.buffering;
      }
      if (!starting) document.getElementById('btn-streamer-start').disabled = curCreatorObj?.platform === 'upload';

      if (curCreatorObj?.reconnecting || curCreatorObj?.buffering) {
        streamerPill.textContent = curCreatorObj.reconnecting ? 'Reconnecting…' : 'Buffering…';
        btnStart.classList.add('hidden');
        btnStop.classList.remove('hidden');
        timer.textContent = '—';
        liveDot.className = 'hidden';
      } else if (isCurRecording) {
        streamerPill.className = "flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-red-950/80 text-red-200 border border-red-800 shadow-sm";
        streamerPill.innerHTML = `<span class="w-2 h-2 rounded-full bg-red-500 animate-ping"></span><span class="font-bold">RECORDING #${escapeHtml(activeCreator)}</span>`;
        btnStart.classList.add('hidden');
        btnStop.classList.remove('hidden');
        liveDot.className = "w-2 h-2 rounded-full bg-red-500 animate-pulse";

        const hrs = String(Math.floor(elapsed / 3600)).padStart(2, '0');
        const mins = String(Math.floor((elapsed % 3600) / 60)).padStart(2, '0');
        const secs = String(elapsed % 60).padStart(2, '0');
        timer.textContent = `${hrs}:${mins}:${secs}`;
      } else {
        streamerPill.className = "flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-neutral-900 text-neutral-400 border border-neutral-800";
        streamerPill.innerHTML = `<span class="w-2 h-2 rounded-full bg-neutral-600"></span><span>Standby</span>`;
        btnStart.classList.remove('hidden');
        btnStop.classList.add('hidden');
        liveDot.className = "w-2 h-2 rounded-full bg-neutral-600";
        timer.textContent = "00:00:00";
      }

      // Update streamer live badge
      const liveBadge = document.getElementById('streamer-live-badge');
      if (liveBadge) {
        if (curCreatorObj && curCreatorObj.is_live) liveBadge.classList.remove('hidden');
        else liveBadge.classList.add('hidden');
      }

      // Update Custom Range Recording button state
      const btnCustomStart = document.getElementById('btn-custom-rec-start');
      const btnCustomStop = document.getElementById('btn-custom-rec-stop');
      const labelCustomStop = document.getElementById('label-custom-rec-stop');
      const isCustomRecActive = curCreatorObj ? curCreatorObj.is_custom_recording : (data.custom_rec_active || false);
      const customSec = curCreatorObj ? (curCreatorObj.custom_rec_elapsed || 0) : (data.custom_rec_elapsed || 0);

      if (btnCustomStart && btnCustomStop) {
        if (isCustomRecActive) {
          btnCustomStart.classList.add('hidden');
          btnCustomStop.classList.remove('hidden');
          const m = String(Math.floor(customSec / 60)).padStart(2, '0');
          const s = String(customSec % 60).padStart(2, '0');
          if (labelCustomStop) labelCustomStop.textContent = `⏹ Stop & Save Segment (${m}:${s})`;
        } else {
          btnCustomStart.classList.remove('hidden');
          btnCustomStop.classList.add('hidden');
        }
      }

      // 3. Chart update
      if (data.bucket_history?.length && data.active_creator === activeCreator) {
        if (!chartInstance) initChart();
        if (chartInstance) {
          chartInstance.data.labels = data.bucket_history.map(b => b.time);
          chartInstance.data.datasets[0].data = data.bucket_history.map(b => b.count);
          chartInstance.data.datasets[0].backgroundColor = data.bucket_history.map(b => 
            b.is_spike ? 'rgba(255, 255, 255, 1)' : (b.is_live ? 'rgba(212, 212, 216, 0.95)' : 'rgba(255, 255, 255, 0.8)')
          );
          chartInstance.data.datasets[1].data = data.bucket_history.map(b => b.median);
          chartInstance.data.datasets[2].data = data.bucket_history.map(b => b.threshold);
          chartInstance.update();
        }
      }

      // Live Chat Badge update
      const liveChan = document.getElementById('chat-live-channel');
      if (liveChan) {
        const plat = (data.platform || 'TWITCH').toUpperCase();
        const target = data.target_name || activeCreator || 'LIVE';
        liveChan.textContent = `${plat}: #${target}`;
      }

      // 4. Log Box
      const logBox = document.getElementById('log-box');
      if (data.logs && logBox.dataset.signature !== JSON.stringify(data.logs)) {
        logBox.dataset.signature = JSON.stringify(data.logs);
        const stickToEnd = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 24;
        logBox.innerHTML = data.logs.map(l => `<div class="leading-relaxed">${escapeHtml(l)}</div>`).join('');
        if (stickToEnd) logBox.scrollTop = logBox.scrollHeight;
      }

      // 5. Sidebar creators list
      updateSidebarCreators(allCreatorsData);

      // 6. Home dropdown creator selector
      updateHomeCreatorDropdown(allCreatorsData);

      // 7. Clips List
      renderClipsList();
    }

    let lastCreators = '';
    function updateSidebarCreators(creators) {
      const signature = JSON.stringify([currentView, activeCreator, creators]);
      if (signature === lastCreators) return;
      lastCreators = signature;
      const container = document.getElementById('creators-sidebar-list');
      if (!container) return;

      if (!creators || creators.length === 0) {
        container.innerHTML = `<div class="text-xs text-neutral-500 px-3 py-2">No creators yet.</div>`;
        return;
      }

      container.innerHTML = creators.map(c => {
        const isSelected = (currentView === 'STREAMER' && (activeCreator || '').toLowerCase() === c.name.toLowerCase());
        const activeClass = isSelected
          ? 'bg-white/10 text-white shadow-[0_0_15px_rgba(255,255,255,0.08)] border border-white/15'
          : 'text-neutral-400 hover:text-white hover:bg-white/[0.04] border border-transparent';

        return `
          <div role="button" tabindex="0" onkeydown="if(event.target===this && ['Enter',' '].includes(event.key)){event.preventDefault();this.click()}" onclick="onSidebarCreatorClick(${handlerArgument(c.name)})"
            class="flex items-center justify-between px-2.5 py-2 rounded-xl text-sm font-medium transition cursor-pointer group ${activeClass}">
            <div class="flex items-center gap-2.5 overflow-hidden">
              <div class="relative shrink-0">
                <img loading="lazy" decoding="async" src="${escapeHtml(c.avatar)}" onerror="this.onerror=null;this.src='/static/avatars/default.svg'"
                  class="w-7 h-7 rounded-full object-cover shrink-0 border ${c.is_recording ? 'border-red-500 ring-2 ring-red-500 animate-pulse' : (c.is_live ? 'border-red-500 ring-2 ring-red-500/40' : 'border-neutral-800')}" />
                ${c.is_recording ? `
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full animate-ping"></span>
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full"></span>
                ` : (c.is_live ? `
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full animate-ping"></span>
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full"></span>
                ` : '')}
              </div>
              <span class="truncate text-xs font-semibold">${escapeHtml(c.name)}</span>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              ${c.is_custom_recording ? `
                <span class="bg-neutral-800 text-neutral-300 font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-neutral-700" title="Custom recording in progress">
                  REC-SEG
                </span>
              ` : ''}
              ${c.is_recording ? `
                <span class="bg-red-600 text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono" title="Recording & clipping in progress">
                  REC
                </span>
              ` : (c.is_live ? `
                <span class="bg-[#ef233c] text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-red-400/50">
                  LIVE
                </span>
              ` : '')}
              ${c.clip_count > 0 ? `<span class="text-[10px] font-mono font-bold text-neutral-400 bg-white/5 border border-white/10 px-1.5 py-0.5 rounded">${c.clip_count}</span>` : ''}
              <button onclick="event.stopPropagation(); removeCreator(${handlerArgument(c.name)})"
                title="Remove creator"
                class="opacity-0 group-hover:opacity-100 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer">
                <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
              </button>
            </div>
          </div>
        `;
      }).join('');
    }

    function updateHomeCreatorDropdown(creators) {
      ['home-select-creator', 'all-select-creator'].forEach(id => {
        const select = document.getElementById(id);
        if (!select) return;
        const version = JSON.stringify(creators.map(c => [c.name, c.handle, c.is_live, c.platform]));
        if (select.dataset.version === version) return;
        select.dataset.version = version;
        const cur = select.value;
        select.innerHTML = `<option value="">Select creator</option>` + creators.map(c => `
          <option value="${escapeHtml(c.name)}" ${cur === c.name ? 'selected' : ''}>
            ${c.is_live ? '[LIVE] ' : ''}${escapeHtml(c.name)} (${escapeHtml((c.platform || 'Twitch').toUpperCase())})
          </option>
        `).join('');
      });
    }

    function onSidebarCreatorClick(name) {
      const c = allCreatorsData.find(item => item.name === name);
      if (c) {
        switchView('STREAMER', c);
      }
    }

    function renderClipsList() {
      const clipsList = document.getElementById('clips-list');
      const countBadge = document.getElementById('filtered-count-badge');
      if (!clipsList) return;

      const filtered = (!activeCreator || activeCreator === 'ALL')
        ? allClipsData
        : allClipsData.filter(c => c.streamer === activeCreator);

      if (countBadge) countBadge.textContent = filtered.length;

      if (filtered.length === 0) {
        clipsList.innerHTML = `<div class="text-center py-6 text-xs text-neutral-500">No clips found for ${escapeHtml(activeCreator || 'this creator')}.</div>`;
        return;
      }

      clipsList.innerHTML = filtered.map(c => `
        <div onclick="playClip(${handlerArgument(c.url)}, ${handlerArgument(c.srt_url || '')}, ${handlerArgument(c.name)}, ${handlerArgument(c.headline || '')})"
          class="p-2.5 rounded-lg border border-neutral-800/80 hover:border-neutral-600 bg-[#121215] hover:bg-[#18181c] transition flex items-center justify-between cursor-pointer group text-left">
          <div class="truncate pr-2">
            <div class="text-xs font-medium text-neutral-200 truncate group-hover:text-white">${escapeHtml(c.name)}</div>
            <div class="text-[10px] text-neutral-500 font-mono mt-0.5">${escapeHtml(c.streamer)} &bull; ${c.created_at} &bull; ${c.size_mb} MB ${c.has_srt ? '&bull; <span class="text-neutral-300 font-semibold">SRT</span>' : ''}</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button onclick="event.stopPropagation(); deleteSingleClip(${handlerArgument(c.url)})" title="Delete clip" class="opacity-0 group-hover:opacity-100 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer">
              <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
            </button>
            <span class="text-xs text-neutral-500 group-hover:text-white font-mono transition">&rarr;</span>
          </div>
        </div>
      `).join('');
    }

    async function playClip(videoUrl, srtUrl, clipName, headline = null) {
      selectedClip = clipName;
      const player = document.getElementById('clip-player');
      const placeholder = document.getElementById('player-placeholder');
      const badge = document.getElementById('preview-badge');
      const replayBar = document.getElementById('replay-controls');
      const actions = document.getElementById('clip-actions');
      const btnVideo = document.getElementById('btn-download-video');
      const btnSrt = document.getElementById('btn-download-srt');
      const subOverlay = document.getElementById('sub-overlay');
      const headerBadge = document.getElementById('clip-header-badge');
      const headerTitle = document.getElementById('clip-header-title');

      badge.textContent = clipName;
      player.loop = isLooping;
      player.classList.remove('hidden');
      placeholder.classList.add('hidden');
      replayBar.classList.remove('hidden');
      actions.classList.remove('hidden');

      const found = allClipsData.find(c => c.name === clipName || c.url === videoUrl);
      const cleanTitle = clipName.replace(/_\d{8}_\d{6}.*/, '').replace(/clip_\d+_.*/, '').replace(/_/g, ' ').toUpperCase();
      const displayTitle = headline || (found && found.headline) || cleanTitle || "CLIP PREVIEW";
      headerTitle.textContent = displayTitle;
      headerBadge.classList.remove('hidden');

      currentParsedSubtitles = [];
      subOverlay.classList.add('hidden');
      btnVideo.href = videoUrl;
      if (srtUrl) {
        btnSrt.href = srtUrl;
        btnSrt.classList.remove('hidden');
        loadSubtitles(srtUrl, videoUrl);
      } else {
        btnSrt.classList.add('hidden');
        subOverlay.classList.add('hidden');
        currentParsedSubtitles = [];
      }

      player.onloadedmetadata = () => {
        const dur = player.duration || 0;
        document.getElementById('time-duration').textContent = formatSeconds(dur);
        document.getElementById('seek-bar').value = 0;
      };

      player.ontimeupdate = () => {
        const cur = player.currentTime || 0;
        const dur = player.duration || 1;
        document.getElementById('time-current').textContent = formatSeconds(cur);
        document.getElementById('seek-bar').value = ((cur / dur) * 100).toFixed(1);

        if (currentParsedSubtitles.length > 0) {
          const activeSub = currentParsedSubtitles.find(s => cur >= s.start && cur <= s.end);
          const subText = document.getElementById('sub-text');
          if (activeSub) {
            subText.textContent = activeSub.text.toUpperCase();
            subOverlay.classList.remove('hidden');
          } else {
            subOverlay.classList.add('hidden');
          }
        }
      };

      player.onended = () => {
        if (!isLooping) {
          document.getElementById('main-play-icon').textContent = "↺";
        }
      };
      player.src = videoUrl;
      try {
        await player.play();
        document.getElementById('main-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('main-play-icon').textContent = "▶";
      }
    }

    function togglePlay() {
      const player = document.getElementById('clip-player');
      if (player.paused) {
        player.play();
        document.getElementById('main-play-icon').textContent = "⏸";
      } else {
        player.pause();
        document.getElementById('main-play-icon').textContent = "▶";
      }
    }

    function seekRelative(sec) {
      const player = document.getElementById('clip-player');
      if (!player.src) return;
      player.currentTime = Math.max(0, Math.min(player.duration || 0, player.currentTime + sec));
    }

    function onSeekChange(percent) {
      const player = document.getElementById('clip-player');
      if (!player.duration) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleLoop() {
      const player = document.getElementById('clip-player');
      isLooping = !isLooping;
      player.loop = isLooping;
      const btn = document.getElementById('btn-player-loop');
      if (isLooping) {
        btn.className = "text-white font-bold transition p-1 cursor-pointer scale-110";
      } else {
        btn.className = "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
      }
    }

    function prevClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.name === selectedClip);
      if (idx <= 0) idx = list.length - 1;
      else idx -= 1;
      const c = list[idx];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function nextClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.name === selectedClip);
      if (idx === -1 || idx >= list.length - 1) idx = 0;
      else idx += 1;
      const c = list[idx];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function shuffleClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      const rnd = Math.floor(Math.random() * list.length);
      const c = list[rnd];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function getFilteredClips() {
      return (!activeCreator || activeCreator === 'ALL')
        ? allClipsData
        : allClipsData.filter(c => c.streamer === activeCreator);
    }

    function formatSeconds(sec) {
      if (isNaN(sec)) return "0:00";
      const m = Math.floor(sec / 60);
      const s = Math.floor(sec % 60);
      return `${m}:${String(s).padStart(2, '0')}`;
    }

    async function loadSubtitles(srtUrl, videoUrl) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok) return;
        const srtText = await res.text();
        if (document.getElementById('clip-player').getAttribute('src') === videoUrl) currentParsedSubtitles = parseSRT(srtText);
      } catch (err) {
        console.error("Subtitle error:", err);
      }
    }

    function parseSRT(srt) {
      const items = [];
      const blocks = srt.trim().replace(/\r\n/g, '\n').split(/\n\s*\n/);

      for (const block of blocks) {
        const lines = block.split('\n');
        if (lines.length >= 2) {
          const timeLine = lines[1].includes('-->') ? lines[1] : (lines[0].includes('-->') ? lines[0] : null);
          if (!timeLine) continue;
          const [startStr, endStr] = timeLine.split('-->').map(s => s.trim());
          const textLines = lines.slice(lines.indexOf(timeLine) + 1).join(' ').trim();

          const startSec = timeToSeconds(startStr);
          const endSec = timeToSeconds(endStr);
          if (startSec !== null && endSec !== null && textLines) {
            items.push({ start: startSec, end: endSec, text: textLines });
          }
        }
      }
      return items;
    }

    function timeToSeconds(tStr) {
      const m = tStr.match(/(\d+):(\d+):(\d+)[,.](\d+)/);
      if (!m) return null;
      return parseInt(m[1]) * 3600 + parseInt(m[2]) * 60 + parseInt(m[3]) + parseInt(m[4]) / 1000;
    }

    function updatePlayerEmbed(target) {
      const frame = document.getElementById('stream-frame');
      const placeholder = document.getElementById('stream-placeholder');
      const t = target.trim();
      frame.removeAttribute('src');
      frame.classList.add('hidden');
      placeholder.classList.remove('hidden');
      placeholder.textContent = 'Choose a saved clip to preview it.';
      if (!t) return;

      let url;
      try {
        url = new URL(t.includes('://') ? t : t.includes('/') ? 'https://' + t : 'https://twitch.tv/' + t);
      } catch { return; }
      const host = url.hostname.replace(/^www\./, '');
      const path = url.pathname.split('/').filter(Boolean);
      if (['youtube.com','m.youtube.com','youtu.be'].includes(host)) {
        const id = host === 'youtu.be' ? path[0] : url.searchParams.get('v') || path[1];
        if (!/^[a-zA-Z0-9_-]{11}$/.test(id || '')) {
          placeholder.textContent = 'Paste a YouTube watch link to preview this live stream.';
          return;
        }
        frame.src = 'https://www.youtube.com/embed/' + encodeURIComponent(id) + '?autoplay=1';
      } else {
        const channel = (path[0] || '').replace(/^@/, '');
        if (!/^[a-zA-Z0-9_-]{1,40}$/.test(channel)) return;
        if (host === 'kick.com') {
          frame.src = 'https://player.kick.com/' + encodeURIComponent(channel);
        } else if (host === 'twitch.tv') {
          frame.src = 'https://player.twitch.tv/?' + new URLSearchParams({
            channel, parent: location.hostname, muted: 'true'
          });
        } else return;
      }

      placeholder.classList.add('hidden');
      frame.classList.remove('hidden');
    }

    async function openRecordingsFolder() {
      try {
        const response = await fetch('/api/open-folder', { method: 'POST' });
        const result = await response.json();
        if (!response.ok || result.status !== 'ok') throw new Error('Folder unavailable');
      } catch (err) {
        showToast("Unable to open the clips folder on the studio computer.", "error");
      }
    }

    // Modal controls for + New Creator
    function openNewCreatorModal() {
      document.getElementById('modal-new-creator').classList.remove('hidden');
      document.getElementById('modal-input-name').focus();
    }

    function closeNewCreatorModal() {
      document.getElementById('modal-new-creator').classList.add('hidden');
    }

    async function submitNewCreator() {
      const name = document.getElementById('modal-input-name').value.trim();
      const platform = document.getElementById('modal-select-platform').value;
      const handle = document.getElementById('modal-input-handle').value.trim() || name;

      if (!name) {
        showToast("Please enter a creator name.", "warning");
        return;
      }

      try {
        const res = await fetch('/api/creators', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name, handle: handle, platform: platform })
        });
        const data = await res.json();
        if (res.ok) {
          closeNewCreatorModal();
          showToast(`Added creator '${name}'`, "success");
          pollStatus();
          switchView('STREAMER', {name, handle, platform});
        } else {
          showToast(data.detail || 'Could not add creator', "error");
        }
      } catch (err) {
        showToast("Connection error adding creator: " + err, "error");
      }
    }

    async function removeCreator(name) {
      if (!name) return;
      try {
        await postAction('/api/creators/remove', {name});
        if (activeCreator && activeCreator.toLowerCase() === name.toLowerCase()) switchView('HOME');
        pollStatus();
      } catch (error) { reportError(error); }
    }

    async function moveToTrash(path, body) {
      try {
        await postAction(path, body);
        pollStatus();
        return true;
      } catch (error) {
        reportError(error);
        pollStatus();
        return false;
      }
    }

    async function deleteSessionVideos(streamer) {
      if (!streamer) return false;
      const lower = streamer.toLowerCase();
      allSessionsData = allSessionsData.filter(s => (s.streamer || '').toLowerCase() !== lower);
      allClipsData = allClipsData.filter(c => (c.streamer || '').toLowerCase() !== lower);
      renderClipsList();
      renderAllVideosView();
      return moveToTrash('/api/videos/delete-session', {streamer});
    }

    async function deleteSingleClip(url) {
      if (!url) return false;
      allClipsData = allClipsData.filter(c => c.url !== url);
      allSessionsData.forEach(s => {
        if (s.clips) {
          s.clips = s.clips.filter(c => c.url !== url);
          s.clip_count = s.clips.length;
        }
      });
      renderClipsList();
      renderAllVideosView();
      const player = document.getElementById('clip-player');
      if (player.getAttribute('src') === url) resetPreview();
      return moveToTrash('/api/clips/delete', {url});
    }

    function resetPreview() {
      selectedClip = null;
      const player = document.getElementById('clip-player');
      player.pause();
      player.removeAttribute('src');
      player.load();
      for (const id of ['clip-player', 'clip-actions', 'clip-header-badge', 'sub-overlay', 'replay-controls']) {
        document.getElementById(id).classList.add('hidden');
      }
      document.getElementById('player-placeholder').classList.remove('hidden');
      document.getElementById('preview-badge').textContent = 'Select a clip';
    }

    // Encode data as a JS string literal before embedding it in an HTML attribute.
    function handlerArgument(value) {
      return escapeHtml(JSON.stringify(String(value ?? '')));
    }

    function escapeHtml(str) {
      if (!str) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }


    let allSessionsData = [];
    let modalParsedSubs = [];
    let modalLooping = false;

    const previews = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const video = entry.target;
        video.src = video.dataset.src;
        previews.unobserve(video);
      }
    }, {rootMargin: '250px'});
    function renderAllVideosView() {
      previews.disconnect();
      const container = document.getElementById('all-sessions-container');
      if (!container) return;

      document.getElementById('library-total').textContent = '';
      if (!allSessionsData || allSessionsData.length === 0) {
        container.innerHTML = `
          <div class="text-center py-16 glass-card rounded-2xl border border-white/10">
            <p class="text-sm font-semibold text-white">No recorded broadcast sessions yet.</p>
            <p class="text-xs text-neutral-500 mt-1">Paste a stream link above or start monitoring creators to generate clips.</p>
          </div>
        `;
        return;
      }

      const matches = filteredSessions();
      if (!matches.length) {
        container.innerHTML = '<p class="text-sm text-neutral-400">No matches. Try another filter or search.</p>';
        return;
      }
      container.innerHTML = matches.map(session => `
        <div class="glass-card rounded-3xl p-5 shadow-2xl space-y-4 border border-white/10">
          
          <!-- Session Header Card (Cinematic Studio Header) -->
          <div class="bg-black/50 rounded-2xl border border-white/[0.08] p-3.5 shadow-lg flex flex-wrap gap-2 items-center justify-between">
            <div class="flex items-center gap-4 overflow-hidden">
              <div class="relative w-32 md:w-40 aspect-video rounded-xl bg-neutral-900 overflow-hidden shrink-0 shadow-md cursor-pointer group border border-white/10"
                   onclick="openReviewModal(${handlerArgument(session.recording_url || session.clips[0]?.url || '')}, ${handlerArgument(session.recording_url ? '' : session.clips[0]?.srt_url || '')}, ${handlerArgument(session.recording_url ? session.title : session.clips[0]?.headline || session.title)})">
                <img loading="lazy" decoding="async" src="${escapeHtml(session.thumb)}" onerror="this.onerror=null;this.src='/static/avatars/default.svg'" class="w-full h-full object-cover group-hover:scale-105 transition" />
                ${session.is_live ? `
                  <span class="absolute top-1.5 left-1.5 bg-[#ef233c] text-white font-black text-[9px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow z-10 animate-pulse border border-red-400/50">
                    LIVE
                  </span>
                ` : ''}
                <span class="absolute bottom-1 right-1 bg-black/85 text-white font-mono text-[10px] font-bold px-1.5 py-0.5 rounded shadow border border-white/10">
                  ${session.recording_url ? session.duration : session.clips[0]?.duration_str || 'Finalizing'}
                </span>
                <div class="absolute inset-0 bg-black/40 opacity-0 group-hover:opacity-100 transition flex items-center justify-center text-white text-xs font-bold">
                  ▶ Review
                </div>
              </div>
              <div class="overflow-hidden">
                <div class="flex items-center gap-2.5 truncate">
                  ${session.is_live ? `
                    <span class="bg-[#ef233c] text-white font-black text-[10px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow animate-pulse shrink-0 border border-red-400/50">
                      LIVE
                    </span>
                  ` : ''}
                  <h3 class="font-black text-sm md:text-base text-white truncate">${escapeHtml(session.title)}</h3>
                </div>
                <p class="text-xs text-neutral-400 font-medium truncate mt-1">
                  ${escapeHtml(session.category)} &bull; ${session.clip_count} ${session.clip_count === 1 ? 'clip' : 'clips'} &bull; ${session.clips.length ? 'Updated ' + new Date(session.clips[0].modified * 1000).toLocaleDateString() : 'Recording'}
                </p>
              </div>
            </div>

            <!-- Header Action Icons -->
            <div class="flex items-center gap-2.5 text-neutral-400 shrink-0">
              ${session.recording_url ? `<a href="${escapeHtml(session.recording_url)}" download title="Download full recording" class="text-xs text-neutral-300">Download recording</a>` : ''}
              <button onclick="deleteSessionVideos(${handlerArgument(session.streamer)})" title="Delete video list (keeps creator)" class="p-2 hover:text-rose-400 hover:bg-white/10 rounded-xl transition cursor-pointer">
                <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
              </button>
            </div>
          </div>

          <!-- Horizontal Grid of 9:16 Shorts Cards (Cinematic Studio Cards) -->
          <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3.5">
            ${session.clips.map(c => `
              <div onclick="openReviewModal(${handlerArgument(c.url)}, ${handlerArgument(c.srt_url || '')}, ${handlerArgument(c.headline || session.streamer.toUpperCase())})"
                class="aspect-[9/16] rounded-2xl overflow-hidden relative shadow-lg hover:shadow-[0_0_25px_rgba(255,255,255,0.15)] border border-white/10 cursor-pointer group bg-black transition-all hover:scale-[1.03]">
                
                <!-- 9:16 Background Video with Blurred Extension -->
                <video data-src="${escapeHtml(c.url)}" playsinline muted preload="metadata" class="w-full h-full object-contain pointer-events-none"></video>

                <!-- Top-Right Duration Badge (e.g. 0:17) -->
                <div class="absolute top-2.5 right-2.5 z-10 pointer-events-none">
                  <span class="bg-black/90 text-white border border-white/20 font-bold text-[10px] px-2 py-0.5 rounded-md shadow-md font-mono">
                    ${c.duration_str}
                  </span>
                </div>

                <!-- Top Floating White Headline Banner (Centered Upper Third) -->
                <div class="absolute top-11 inset-x-2 z-10 flex justify-center pointer-events-none">
                  <div class="bg-white text-black font-black text-[11px] px-3 py-1 rounded-md shadow-2xl uppercase tracking-wider text-center max-w-[85%] truncate">
                    ${escapeHtml(c.headline || session.streamer.toUpperCase())}
                  </div>
                </div>

                <!-- Hover Play Icon Overlay -->
                <div class="absolute inset-0 bg-black/25 opacity-0 group-hover:opacity-100 transition flex items-center justify-center z-20">
                  <div class="w-10 h-10 rounded-full bg-white/95 text-neutral-900 flex items-center justify-center shadow-lg font-bold">
                    ▶
                  </div>
                </div>

                <button class="star-clip" aria-label="Favorite clip" aria-pressed="${marked(c.url)}" onclick="event.stopPropagation(); toggleFavorite(${handlerArgument(c.url)})">★</button>
                <button onclick="event.stopPropagation(); deleteSingleClip(${handlerArgument(c.url)})" title="Delete this video" class="absolute bottom-2.5 right-2.5 z-30 opacity-0 group-hover:opacity-100 p-1.5 bg-black/80 hover:bg-red-600 text-white rounded-lg transition shadow-md cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
                </button>

              </div>
            `).join('')}
          </div>

        </div>
        </div>
      `).join('');
      container.querySelectorAll('video[data-src]').forEach(video => previews.observe(video));
    }

    // Modal Review Controls
    let currentModalVideoUrl = '';

    async function openReviewModal(videoUrl, srtUrl, headline) {
      currentModalVideoUrl = videoUrl;
      document.getElementById('collection').value = localStorage.getItem('collection:' + videoUrl) || '';
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      const title = document.getElementById('modal-review-title');
      const headerTitle = document.getElementById('modal-header-title');
      const subOverlay = document.getElementById('modal-sub-overlay');
      const dlVideo = document.getElementById('btn-modal-dl-video');
      const dlSrt = document.getElementById('btn-modal-dl-srt');

      if (!videoUrl) return showToast("Recording is still being finalized.", "warning");
      const recording = videoUrl.startsWith('/rec/');
      modal.classList.toggle('recording-preview', recording);
      modalParsedSubs = [];
      subOverlay.classList.add('hidden');
      document.getElementById('clip-title-input').value = headline || '';
      title.textContent = headline || 'Clip review';
      headerTitle.textContent = headline || "CLIP PREVIEW";
      dlVideo.href = videoUrl;

      if (srtUrl) {
        dlSrt.href = srtUrl;
        dlSrt.classList.remove('hidden');
        loadModalSubtitles(srtUrl, videoUrl);
      } else {
        dlSrt.classList.add('hidden');
        subOverlay.classList.add('hidden');
        modalParsedSubs = [];
      }

      player.loop = modalLooping;
      modal.classList.remove('hidden');

      player.onloadedmetadata = () => {
        const dur = player.duration || 0;
        document.getElementById('modal-time-dur').textContent = formatSeconds(dur);
        document.getElementById('modal-seek').value = 0;
        const startEl = document.getElementById('trim-start-sec');
        const endEl = document.getElementById('trim-end-sec');
        const trimFb = document.getElementById('trim-feedback');
        if (startEl) startEl.value = '0';
        startEl.max = endEl.max = String(dur);
        endEl.value = String(Math.floor(dur * 1000) / 1000);
        syncCuts();
        if (trimFb) trimFb.classList.add('hidden');
      };

      player.ontimeupdate = () => {
        const cur = player.currentTime || 0;
        const dur = player.duration || 1;
        document.getElementById('modal-time-cur').textContent = formatSeconds(cur);
        document.getElementById('modal-seek').value = ((cur / dur) * 100).toFixed(1);

        if (modalParsedSubs.length > 0) {
          const activeSub = modalParsedSubs.find(s => cur >= s.start && cur <= s.end);
          const subText = document.getElementById('modal-sub-text');
          if (activeSub) {
            subText.textContent = activeSub.text.toUpperCase();
            subOverlay.classList.remove('hidden');
          } else {
            subOverlay.classList.add('hidden');
          }
        }
      };

      player.onended = () => {
        if (!modalLooping) {
          document.getElementById('modal-play-icon').textContent = "↺";
        }
      };
      player.src = videoUrl;
      try {
        await player.play();
        document.getElementById('modal-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('modal-play-icon').textContent = "▶";
      }
    }

    function closeReviewModal() {
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      currentModalVideoUrl = '';
      player.pause();
      player.removeAttribute('src');
      player.load();
      modal.classList.add('hidden');
    }

    async function saveClipTitle(event) {
      event.preventDefault();
      const url = currentModalVideoUrl;
      const input = document.getElementById('clip-title-input');
      if (!url || !input.value.trim()) return showToast('Enter a title first.', 'warning');
      try {
        const result = await postAction('/api/clips/title', {clip_url: url, title: input.value.trim()});
        if (url !== currentModalVideoUrl) return;
        input.value = result.title;
        document.getElementById('modal-review-title').textContent = result.title;
        document.getElementById('modal-header-title').textContent = result.title;
        showToast('Title saved.', 'success');
        pollStatus();
      } catch (error) { reportError(error); }
    }

    function setTrimPoint(which) {
      const player = document.getElementById('modal-video-player');
      if (!player) return;
      const cur = (player.currentTime || 0).toFixed(1);
      const el = document.getElementById(which === 'start' ? 'trim-start-sec' : 'trim-end-sec');
      if (el) el.value = cur;
      syncCuts();
    }

    async function trimModalClip() {
      if (!currentModalVideoUrl) return;
      const startSec = parseFloat(document.getElementById('trim-start-sec')?.value || '0');
      const endSec = parseFloat(document.getElementById('trim-end-sec')?.value || '0');
      const btn = document.getElementById('btn-modal-trim-save');
      const fb = document.getElementById('trim-feedback');
      const source = currentModalVideoUrl;
      const duration = document.getElementById('modal-video-player').duration;
      if (!Number.isFinite(duration) || startSec < 0 || endSec > duration || !(endSec - startSec >= 0.5)) {
        if (fb) {
          fb.textContent = 'Choose at least 0.5s within this clip.';
          fb.className = 'font-mono text-[10px] text-rose-400';
          fb.classList.remove('hidden');
        }
        return;
      }
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Trimming...';
      }
      try {
        const res = await fetch('/api/clips/trim', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            clip_url: currentModalVideoUrl,
            start_sec: startSec,
            end_sec: endSec
          })
        });
        const data = await res.json();
        if (res.ok && data.clip_url) {
          if (fb) {
            fb.textContent = 'Saved trimmed clip!';
            fb.className = 'font-mono text-[10px] text-emerald-400';
            fb.classList.remove('hidden');
          }
          await pollStatus();
          if (source === currentModalVideoUrl) openReviewModal(data.clip_url, data.srt_url || '', document.getElementById('modal-header-title')?.textContent || 'Trimmed Clip');
        } else {
          if (fb) {
            fb.textContent = data.detail || 'Trim failed';
            fb.className = 'font-mono text-[10px] text-rose-400';
            fb.classList.remove('hidden');
          }
        }
      } catch (err) {
        if (fb) {
          fb.textContent = 'Network error';
          fb.className = 'font-mono text-[10px] text-rose-400';
          fb.classList.remove('hidden');
        }
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = 'Save Trim';
        }
      }
    }

    async function exportCaptionedModalClip() {
      if (!currentModalVideoUrl) return;
      const btn = document.getElementById('btn-modal-burn-export');
      const origText = btn ? btn.textContent : 'Burn Captions MP4';
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Rendering...';
      }
      try {
        const res = await fetch('/api/clips/burn', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            clip_url: currentModalVideoUrl,
            include_headline: true,
            quality: document.getElementById('export-quality').value,
            watermark: document.getElementById('watermark').value,
            include_subtitles: document.getElementById('caption-style').value !== 'off',
            caption_style: document.getElementById('caption-style').value === 'off'
              ? 'white' : document.getElementById('caption-style').value
          })
        });
        const data = await res.json();
        if (res.ok && data.download_url) {
          showToast("Export ready. Downloading MP4…", "success");
          const a = document.createElement('a');
          a.href = data.download_url;
          a.download = data.filename || 'clip_captioned.mp4';
          document.body.appendChild(a);
          a.click();
          a.remove();
        } else {
          showToast(data.detail || 'Could not burn captions into clip.', "error");
        }
      } catch (err) {
        showToast('Export error: ' + err, "error");
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = origText;
        }
      }
    }

    async function deleteModalClip() {
      if (!currentModalVideoUrl) return;
      const url = currentModalVideoUrl;
      if (await deleteSingleClip(url) && currentModalVideoUrl === url) closeReviewModal();
    }

    async function loadModalSubtitles(srtUrl, videoUrl) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok) return;
        const srtText = await res.text();
        if (videoUrl === currentModalVideoUrl) modalParsedSubs = parseSRT(srtText);
      } catch (err) {
        console.error("Modal sub error:", err);
      }
    }

    function toggleModalPlay() {
      const player = document.getElementById('modal-video-player');
      if (player.paused) {
        player.play();
        document.getElementById('modal-play-icon').textContent = "⏸";
      } else {
        player.pause();
        document.getElementById('modal-play-icon').textContent = "▶";
      }
    }

    function modalSeekRel(sec) {
      const player = document.getElementById('modal-video-player');
      if (!player.src) return;
      player.currentTime = Math.max(0, Math.min(player.duration || 0, player.currentTime + sec));
    }

    function onModalSeek(percent) {
      const player = document.getElementById('modal-video-player');
      if (!player.duration) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleModalLoop() {
      const player = document.getElementById('modal-video-player');
      modalLooping = !modalLooping;
      player.loop = modalLooping;
      const btn = document.getElementById('btn-modal-loop');
      btn.setAttribute("aria-pressed", String(modalLooping));
      btn.className = modalLooping
        ? "text-white font-bold transition p-1 cursor-pointer scale-110"
        : "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
    }

    // ==========================================================
    // AI & Local Model Management (Google Gemini & Local Ollama)
    // ==========================================================
    // ==========================================================
    // Universal AI Engine Management (Single Place for All Types)
    // ==========================================================
    let currentAIProvider = 'ollama';
    let settingsRevision = 0;
    function pendingProvider(pending) {
      document.getElementById('btn-universal-save').disabled = pending;
      document.getElementById('btn-detect-test').disabled = pending;
    }
    let hasSavedAISecret = false;
    let detectDebounceTimer = null;

    function openGeminiModal() {
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.remove('hidden');
      const fb = document.getElementById('universal-feedback');
      if (fb) fb.classList.add('hidden');
      loadAISettings();
    }

    function closeGeminiModal() {
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.add('hidden');
      clearTimeout(detectDebounceTimer);
      settingsRevision++;
      document.getElementById('modal-input-universal-link').value = '';
    }

    function clearUniversalInput() {
      const inp = document.getElementById('modal-input-universal-link');
      if (inp) {
        inp.value = '';
        inp.placeholder = 'Paste Gemini key (AIza...), Ollama URL (http://127.0.0.1:11434), OpenAI, or Groq...';
        onUniversalLinkInput('');
      }
    }

    async function pasteFromClipboard() {
      try {
        const text = await navigator.clipboard.readText();
        const inp = document.getElementById('modal-input-universal-link');
        if (inp && text) {
          inp.value = text.trim();
          onUniversalLinkInput(inp.value);
        }
      } catch (err) {
        const inp = document.getElementById('modal-input-universal-link');
        if (inp) inp.focus();
      }
    }

    function fillPresetLink(type) {
      const inp = document.getElementById('modal-input-universal-link');
      if (!inp) return;
      if (type === 'ollama') {
        inp.value = 'http://127.0.0.1:11434';
      } else if (type === 'gemini') {
        inp.value = '';
        inp.placeholder = 'Paste a Google Gemini API key';
        pendingProvider(true);
        inp.focus();
        inp.select();
        return;
      } else if (type === 'lmstudio') {
        inp.value = 'http://127.0.0.1:1234/v1';
      } else if (type === 'openrouter') {
        inp.value = 'https://openrouter.ai/api/v1';
      } else if (type === 'builtin') {
        inp.value = 'builtin';
      }
      onUniversalLinkInput(inp.value);
    }

    function onUniversalLinkInput(val) {
      pendingProvider(true);
      settingsRevision++;
      clearTimeout(detectDebounceTimer);
      detectDebounceTimer = setTimeout(() => runClientAIDetection(val.trim()), 250);
    }

    async function runClientAIDetection(val) {
      const revision = settingsRevision;
      try {
        const data = await postAction('/api/settings/ai/detect', {api_link: val});
        if (revision === settingsRevision) renderDetectionUI(data.detection);
      } catch (error) {
        if (revision === settingsRevision) showToast('Could not detect the provider. Check the endpoint.', 'warning');
      }
    }

    function renderDetectionUI(det) {
      pendingProvider(false);

      const title = document.getElementById('detect-provider-title');
      const badge = document.getElementById('detect-provider-badge');
      const desc = document.getElementById('detect-provider-desc');
      const dot = document.getElementById('detect-status-dot');
      const chip = document.getElementById('header-engine-chip');
      const pill = document.getElementById('universal-active-pill');
      const modelSelect = document.getElementById('universal-select-model');
      const modelCount = document.getElementById('model-count-label');

      if (title) title.textContent = det.type_label || 'Detected Engine';
      if (badge) {
        badge.textContent = det.type_badge || det.provider.toUpperCase();
        if (det.color === 'emerald') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'indigo') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-indigo-500/20 text-indigo-400 border border-indigo-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'purple' || det.color === 'violet') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-purple-500/20 text-purple-400 border border-purple-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'sky') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-400 border border-sky-500/30 font-bold uppercase shrink-0";
        } else {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-white/10 text-neutral-300 border border-white/20 font-bold uppercase shrink-0";
        }
      }
      if (desc) desc.textContent = det.description || `Model: ${det.model || 'auto'}`;
      if (dot) {
        if (det.provider === 'builtin') {
          dot.className = "w-2.5 h-2.5 rounded-full bg-neutral-400 shrink-0";
        } else if (det.color === 'emerald') {
          dot.className = "w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse shrink-0";
        } else {
          dot.className = "w-2.5 h-2.5 rounded-full bg-indigo-400 animate-pulse shrink-0";
        }
      }
      if (chip) chip.textContent = det.type_badge || det.provider.toUpperCase();
      if (pill) pill.textContent = `Type: ${det.type_label}`;

      const builtin = det.provider === 'builtin';
      const models = [...new Set([det.model, ...(det.models || [])].filter(Boolean))];
      if (builtin) models.splice(0, models.length, 'rule-based');
      modelSelect.replaceChildren(...models.map(name => new Option(builtin ? 'Transcript or file name' : name, name)));
      const custom = document.getElementById('universal-custom-model');
      custom.value = '';
      custom.classList.add('hidden');
      if (!builtin) modelSelect.add(new Option('Enter model name…', '__custom__'));
      modelSelect.disabled = builtin;
      modelCount.textContent = builtin ? 'On device' : 'Provider model';
      onModelSelectChange(modelSelect.value);
    }

    function onModelSelectChange(value) {
      const custom = document.getElementById('universal-custom-model');
      custom.classList.toggle('hidden', value !== '__custom__');
      if (value === '__custom__') custom.focus();
    }

    function selectedModel() {
      const value = document.getElementById('universal-select-model').value;
      return value === '__custom__' ? document.getElementById('universal-custom-model').value.trim() : value;
    }

    async function testUniversalAI() {
      const inp = document.getElementById('modal-input-universal-link');
      const fb = document.getElementById('universal-feedback');
      const btn = document.getElementById('btn-detect-test');

      const rawLink = inp ? inp.value.trim() : '';
      const model = selectedModel();
      if (!model) return showToast('Enter a model name.', 'warning');

      fb.className = "p-3 rounded-xl text-xs font-mono bg-indigo-500/10 text-indigo-300 border border-indigo-500/30";
      fb.textContent = "Testing connection to API link/endpoint...";
      fb.classList.remove('hidden');
      if (btn) btn.disabled = true;

      try {
        const res = await fetch('/api/settings/ai/test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            api_link: rawLink,
            model: model
          })
        });
        const data = await res.json();
        if (res.ok) {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-emerald-500/10 text-emerald-300 border border-emerald-500/30";
          fb.textContent = "✓ " + data.message;
        } else {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
          fb.textContent = "✕ " + (data.detail || "Connection test failed");
        }
      } catch (err) {
        fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
        fb.textContent = "✕ Network error: " + err;
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function saveUniversalAI(overrideLink = null) {
      const inp = document.getElementById('modal-input-universal-link');
      const fb = document.getElementById('universal-feedback');
      const saveBtn = document.getElementById('btn-universal-save');

      const typedLink = inp ? inp.value.trim() : '';
      const rawLink = overrideLink !== null ? overrideLink : ((typedLink === '' && !hasSavedAISecret) ? 'builtin' : typedLink);
      const model = overrideLink === 'builtin' ? 'rule-based' : selectedModel();
      if (!model) return showToast('Enter a model name.', 'warning');

      fb.className = "p-3 rounded-xl text-xs font-mono bg-indigo-500/10 text-indigo-300 border border-indigo-500/30";
      fb.textContent = "Saving title settings…";
      fb.classList.remove('hidden');
      if (saveBtn) saveBtn.disabled = true;

      try {
        const res = await fetch('/api/settings/ai/universal', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            api_link: rawLink,
            model: model,
            validate_connection: false
          })
        });
        const data = await res.json();
        if (res.ok) {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-emerald-500/10 text-emerald-300 border border-emerald-500/30";
          fb.textContent = "✓ " + data.message;
          closeGeminiModal();
          showToast('Title settings saved.', 'success');
          pollStatus();
        } else {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
          fb.textContent = "✕ " + (data.detail || "Failed to save AI configuration");
        }
      } catch (err) {
        fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
        fb.textContent = "✕ Network error: " + err;
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    }

    async function resetToBuiltin() {
      await saveUniversalAI('builtin');
    }

    function updateAISummaryBadges(provider, activeLabel, isConfigured) {
      const topLabel = document.getElementById('top-gemini-label');
      const topBtn = document.getElementById('btn-top-gemini');
      const sideBadge = document.getElementById('sidebar-gemini-badge');
      const drawerStatus = document.getElementById('drawer-gemini-status');

      if (topLabel) topLabel.textContent = activeLabel || (provider === 'ollama' ? "Local Model" : "Gemini AI");
      if (sideBadge) {
        if (provider === 'ollama') {
          sideBadge.textContent = "LOCAL";
          sideBadge.className = "text-[9px] font-mono text-emerald-400 uppercase font-semibold";
        } else if (provider === 'gemini') {
          sideBadge.textContent = isConfigured ? "GEMINI" : "KEY";
          sideBadge.className = isConfigured ? "text-[9px] font-mono text-indigo-400 uppercase font-semibold" : "text-[9px] font-mono text-neutral-500 uppercase font-semibold";
        } else if (provider === 'openai_compat') {
          sideBadge.textContent = "API";
          sideBadge.className = "text-[9px] font-mono text-sky-400 uppercase font-semibold";
        } else {
          sideBadge.textContent = "OFFLINE";
          sideBadge.className = "text-[9px] font-mono text-neutral-400 uppercase font-semibold";
        }
      }
      if (topBtn) {
        if (provider === 'ollama' || isConfigured) {
          topBtn.className = "flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-emerald-500/10 hover:bg-emerald-500/20 border border-emerald-500/30 text-emerald-300 transition cursor-pointer";
        } else {
          topBtn.className = "flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-indigo-500/10 hover:bg-indigo-500/20 border border-indigo-500/30 text-indigo-300 transition cursor-pointer";
        }
      }
      if (drawerStatus) {
        drawerStatus.innerHTML = `<span class="text-white font-semibold">${escapeHtml(activeLabel || provider)}</span>`;
      }
    }

    async function loadAISettings() {
      pendingProvider(true);
      const revision = ++settingsRevision;
      try {
        const res = await fetch('/api/settings/ai');
        if (!res.ok) throw new Error('Could not load saved title settings.');
        const data = await res.json();
        
        if (settingsRevision !== revision) return;
        currentAIProvider = data.provider || 'ollama';
        hasSavedAISecret = Boolean(data.has_saved_secret);

        const inp = document.getElementById('modal-input-universal-link');
        if (inp) {
          if (hasSavedAISecret) {
            inp.value = '';
            inp.placeholder = `Saved: ${data.masked_link || '••••••••'} (paste new key to replace)`;
          } else {
            inp.value = data.provider === 'builtin' ? '' : data.masked_link || '';
            inp.placeholder = 'Paste an API key or local endpoint';
          }
        }

        if (data.detection) {
          const saved = {gemini: data.gemini_model, ollama: data.local_model, openai_compat: data.model};
          renderDetectionUI({...data.detection, model: saved[data.provider] || data.detection.model});
        } else if (data.masked_link) {
          runClientAIDetection(data.masked_link);
        }

        const label = (currentAIProvider === 'gemini')
          ? (data.gemini_has_key ? `Gemini (${(data.gemini_model || '').replace('gemini-', '')})` : "Add Gemini Key")
          : (currentAIProvider === 'ollama' ? `Local (${data.local_model || 'gemma2:9b'})` : (currentAIProvider === 'openai_compat' ? `AI (${data.model || 'API'})` : "Built-in Offline"));
        
        updateAISummaryBadges(currentAIProvider, label, hasSavedAISecret || data.gemini_has_key || (data.masked_link && data.masked_link.length > 5));
      } catch (err) {
        if (settingsRevision === revision) reportError(err);
      }
    }

    let statusPollHandle = null;

    // ==========================================================
    // Trash & Undo Recovery
    // ==========================================================
    async function loadTrashStorageStats() {
      const note = document.getElementById('trash-storage-note');
      if (!note) return;
      try {
        const res = await fetch('/api/storage/stats');
        if (!res.ok) return;
        const data = await res.json();
        const st = data.stats;
        if (st) {
          note.textContent = `Free: ${st.free_mb} MB • Clips: ${st.clips_mb} MB • Raw recordings: ${st.recordings_mb} MB • Trash: ${st.trash_mb} MB (Auto-clean: ${st.retention_rec_hours}h rec / ${st.retention_trash_days}d trash).`;
        }
      } catch (err) {}
    }

    function openTrashModal() {
      const m = document.getElementById('modal-trash');
      if (m) m.classList.remove('hidden');
      loadTrashItems();
    }

    function closeTrashModal() {
      const m = document.getElementById('modal-trash');
      if (m) m.classList.add('hidden');
    }

    async function loadTrashItems() {
      loadTrashStorageStats();
      const listEl = document.getElementById('trash-items-list');
      if (!listEl) return;
      listEl.innerHTML = `<div class="text-xs text-neutral-500 py-6 text-center">Loading Trash...</div>`;
      try {
        const res = await fetch('/api/trash');
        if (!res.ok) throw new Error('Could not load Trash.');
        const data = await res.json();
        const items = data.items || [];
        if (items.length === 0) {
          listEl.innerHTML = `<div class="text-xs text-neutral-500 py-8 text-center">Trash is empty. Deleted clips appear here so you can restore them anytime.</div>`;
          return;
        }
        listEl.innerHTML = items.map(item => `
          <div class="flex items-center justify-between gap-3 p-3 rounded-xl bg-black/50 border border-white/10">
            <div class="overflow-hidden">
              <div class="text-xs font-semibold text-white truncate">${escapeHtml(item.filename)}</div>
              <div class="text-[11px] text-neutral-400 font-mono truncate">${escapeHtml(item.creator)} &bull; ${item.size_mb} MB &bull; ${escapeHtml(item.deleted_at)}</div>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <button onclick="restoreTrashItem(${handlerArgument(item.trash_id)})" class="px-2.5 py-1.5 rounded-lg text-[11px] font-bold bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-300 border border-emerald-500/30 cursor-pointer transition">
                Restore
              </button>
              <button onclick="deleteTrashItemForever(${handlerArgument(item.trash_id)})" class="px-2.5 py-1.5 rounded-lg text-[11px] font-medium bg-rose-500/10 hover:bg-rose-500/20 text-rose-300 border border-rose-500/20 cursor-pointer transition">
                Delete Forever
              </button>
            </div>
          </div>
        `).join('');
      } catch (err) {
        listEl.innerHTML = `<div class="text-xs text-rose-400 py-6 text-center">Failed to load Trash.</div>`;
      }
    }

    async function updateTrash(path, method) {
      try {
        const response = await fetch(path, {method});
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || 'Trash operation failed.');
        showToast(result.message, 'success');
        await loadTrashItems();
        pollStatus();
      } catch (error) { reportError(error); }
    }

    function restoreTrashItem(id) {
      return updateTrash('/api/trash/restore/' + encodeURIComponent(id), 'POST');
    }

    function deleteTrashItemForever(id) {
      if (confirm('Permanently delete this clip and its captions? This cannot be undone.')) {
        return updateTrash('/api/trash/' + encodeURIComponent(id), 'DELETE');
      }
    }

    function emptyAllTrash() {
      if (confirm('Permanently delete every item in Trash? This cannot be undone.')) {
        return updateTrash('/api/trash', 'DELETE');
      }
    }

    async function cleanOldRecordings() {
      if (!confirm('Permanently delete ALL inactive raw recordings, including recent files?')) return;
      const btn = document.getElementById('btn-clean-old-rec');
      const note = document.getElementById('trash-storage-note');
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/storage/cleanup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ clean_all_recordings: true })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Cleanup failed.');
        if (note && data.cleanup) {
          note.textContent = `Cleaned ${data.cleanup.deleted_recordings} raw recording(s), freed ${data.cleanup.freed_mb} MB.`;
        }
      } catch (err) {
        reportError(err);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ==========================================================
    // Toast Notifications & Keyboard Shortcuts
    // ==========================================================
    function showToast(message, type = 'info') {
      const container = document.getElementById('toast-container');
      if (!container) return;
      const styles = {
        success: 'border-emerald-500/35 bg-[#0c1411]/95 text-emerald-200',
        error: 'border-rose-500/35 bg-[#160c0f]/95 text-rose-200',
        warning: 'border-amber-500/35 bg-[#16120b]/95 text-amber-200',
        info: 'border-indigo-500/35 bg-[#0d0f18]/95 text-indigo-100'
      };
      const dots = {
        success: 'bg-emerald-400',
        error: 'bg-rose-400',
        warning: 'bg-amber-400',
        info: 'bg-indigo-400'
      };
      const el = document.createElement('div');
      el.className = `toast-enter pointer-events-auto flex items-center gap-2.5 px-4 py-2.5 rounded-xl border backdrop-blur-xl shadow-2xl text-xs font-medium max-w-sm ${styles[type] || styles.info}`;
      el.innerHTML = `<span class="w-2 h-2 rounded-full shrink-0 ${dots[type] || dots.info}"></span><span class="leading-snug">${escapeHtml(String(message))}</span>`;
      container.appendChild(el);
      setTimeout(() => {
        el.style.opacity = '0';
        el.style.transform = 'translateY(8px)';
        el.style.transition = 'all 0.2s ease';
        setTimeout(() => el.remove(), 220);
      }, 3600);
    }

    const preview = document.querySelector('.editor-preview');
    const clipVideo = document.getElementById('modal-video-player');
    async function fullPreview() {
      try {
        if (document.fullscreenElement) await document.exitFullscreen();
        else if (preview.requestFullscreen) await preview.requestFullscreen();
        else clipVideo.webkitEnterFullscreen();
      } catch {
        showToast('Fullscreen unavailable in this browser.', 'warning');
      }
    }
    preview.addEventListener('click', toggleModalPlay);
    for (const event of ['play', 'pause']) {
      clipVideo.addEventListener(event, () => {
        document.getElementById('modal-play-icon').textContent = clipVideo.paused ? '▶' : '⏸';
      });
    }
    const cutFields = ['start', 'end'].map(side => document.getElementById('trim-' + side + '-sec'));
    const cutHandles = ['start', 'end'].map(side => document.getElementById('cut-' + side));
    function syncCuts() {
      const duration = Number(cutFields[1].max);
      if (!(duration > 0)) return;
      const [a, b] = cutFields.map(input => input.valueAsNumber);
      const valid = a >= 0 && b <= duration && b - a >= 0.499999;
      document.getElementById('cut-duration').textContent = valid
        ? (b - a).toFixed(2) + ' s selected' : 'Select at least 0.5 s inside the video';
      document.getElementById('btn-modal-trim-save').disabled = !valid;
      cutHandles.forEach((handle, index) => {
        handle.max = duration;
        handle.value = cutFields[index].value;
        handle.parentNode.style.setProperty(index ? '--out' : '--in', handle.value / duration * 100 + '%');
      });
    }
    cutHandles.forEach((handle, index) => {
      cutFields[index].addEventListener('input', syncCuts);
      handle.addEventListener('input', () => {
        const limit = Number(cutHandles[1-index].value) + (index ? 0.5 : -0.5);
        const point = index ? Math.max(limit, +handle.value) : Math.min(limit, +handle.value);
        cutFields[index].value = Math.max(0, Math.min(+handle.max, point)).toFixed(3);
        syncCuts();
        clipVideo.currentTime = +handle.value;
      });
    });

    const dialogs = document.querySelectorAll('[role="dialog"]');
    for (const dialog of dialogs) {
      let opener;
      let visible = false;
      new MutationObserver(() => {
        if (visible === !dialog.classList.contains('hidden')) return;
        visible = !visible;
        if (visible) {
          opener = document.activeElement;
          dialog.tabIndex = -1;
          dialog.focus({preventScroll:true});
        } else opener?.focus({preventScroll:true});
      }).observe(dialog, {attributes:true, attributeFilter:['class']});
    }
    document.addEventListener('keydown', e => {
      const dialog = [...dialogs].reverse().find(el => !el.classList.contains('hidden'));
      if (!dialog) return;
      if (e.key === 'Escape' && !document.fullscreenElement) {
        if (dialog.id === 'modal-review-player') closeReviewModal();
        else if (dialog.id === 'modal-gemini-key') closeGeminiModal();
        else dialog.classList.add('hidden');
      }
      if (e.key === 'Tab') {
        const controls = [...dialog.querySelectorAll('input, button, select, textarea, a[href]')]
          .filter(el => !el.disabled && el.getClientRects().length);
        const edge = e.shiftKey ? controls.at(-1) : controls[0];
        if (e.target === dialog || !dialog.contains(e.target) ||
            e.target === (e.shiftKey ? controls[0] : controls.at(-1))) {
          e.preventDefault();
          edge?.focus();
        }
      }
      if (dialog.id !== 'modal-review-player' || e.ctrlKey || e.altKey || e.metaKey ||
          e.target.closest('input, select, textarea, button, a')) return;
      const action = {Space:toggleModalPlay, KeyF:fullPreview,
        ArrowLeft:() => modalSeekRel(-5), ArrowRight:() => modalSeekRel(5)}[e.code];
      if (action) { e.preventDefault(); action(); }
    });

    // Startup
    window.addEventListener('DOMContentLoaded', () => {
      initChart();
      pollStatus();
      if (!statusPollHandle) {
        statusPollHandle = setInterval(() => { if (!document.hidden && !polling) pollStatus(); }, 1500);
      }
    });

const menuButton = document.getElementById('menu-button');
const navigation = document.getElementById('navigation');
function toggleNavigation(open) {
  document.body.classList.toggle('menu-open', open);
  menuButton.setAttribute('aria-expanded', String(open));
  document.querySelector('main').inert = open;
  if (open) document.getElementById('nav-btn-home').focus();
  else if (navigation.contains(document.activeElement)) menuButton.focus();
}
menuButton.onclick = () => toggleNavigation(!document.body.classList.contains('menu-open'));
document.getElementById('scrim').onclick = () => toggleNavigation(false);
navigation.addEventListener('click', e => {
  if (document.body.classList.contains('menu-open') && e.target.closest('[onclick]')) toggleNavigation(false);
}, true);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') toggleNavigation(false);
});
matchMedia('(max-width: 960px)').addEventListener('change', () => toggleNavigation(false));

const librarySearch = document.getElementById('library-search');
const libraryFilter = document.getElementById('library-filter');
const librarySort = document.getElementById('library-sort');
librarySearch.oninput = libraryFilter.onchange = librarySort.onchange = renderAllVideosView;
function marked(url) {
  return localStorage.getItem('favorite:' + url) === '1';
}
function toggleFavorite(url) {
  if (marked(url)) localStorage.removeItem('favorite:' + url);
  else localStorage.setItem('favorite:' + url, '1');
  renderAllVideosView();
}
function saveCollection() {
  const group = document.getElementById('collection').value.trim();
  if (group) localStorage.setItem('collection:' + currentModalVideoUrl, group);
  else localStorage.removeItem('collection:' + currentModalVideoUrl);
  renderAllVideosView();
}
function filteredSessions() {
  const query = librarySearch.value.trim().toLowerCase();
  const mode = libraryFilter.value;
  const group = c => localStorage.getItem('collection:' + c.url) || '';
  const groups = new Set(allSessionsData.flatMap(s => s.clips.map(group)).filter(Boolean));
  for (const opt of libraryFilter.querySelectorAll('[data-group]')) opt.remove();
  for (const name of [...groups].sort()) {
    const opt = new Option('Collection · ' + name, 'group:' + name);
    opt.dataset.group = 'true';
    libraryFilter.add(opt);
  }
  if (mode.startsWith('group:') && groups.has(mode.slice(6))) libraryFilter.value = mode;
  const score = c => librarySort.value === 'size' ? c.size_mb :
    librarySort.value === 'old' ? -c.modified : c.modified;
  const sessions = allSessionsData.map(session => {
    const clips = session.clips.filter(c => {
      if (libraryFilter.value.startsWith('group:') && group(c) !== libraryFilter.value.slice(6)) return false;
      if (mode === 'star' && !marked(c.url)) return false;
      if (mode === 'subs' && !c.has_srt) return false;
      if (mode === 'recordings') return false;
      return [session.streamer, c.name, c.headline, group(c)].join(' ').toLowerCase().includes(query);
    }).sort((a,b) => score(b) - score(a));
    return {...session, clips, clip_count:clips.length};
  }).filter(s => s.clips.length || ((mode === 'all' || mode === 'recordings') &&
    (s.recording_url || (s.is_recording && mode === 'all')) && s.streamer.toLowerCase().includes(query)));
  const top = s => s.clips.length ? score(s.clips[0]) : -Infinity;
  sessions.sort((a,b) => top(b) - top(a));
  const items = sessions.flatMap(s => s.clips);
  const mb = items.reduce((total,c) => total + c.size_mb, 0);
  document.getElementById('library-total').textContent =
    sessions.length + ' sessions · ' + items.length + ' clips · ' + mb.toFixed(1) + ' MB of clips';
  return sessions;
}

// Export only non-secret preferences. Never include credentials or studio URLs.
const preferenceIds = ['home-opt-quality','home-opt-model','home-opt-layout','home-opt-min',
  'caption-style','export-quality','watermark'];
function preferences() {
  return Object.fromEntries(preferenceIds.map(id => [id, document.getElementById(id).value]));
}
function applyPreferences(values) {
  for (const id of preferenceIds) {
    const field = document.getElementById(id);
    const value = values[id];
    if (typeof value !== 'string' || value.length > 32) continue;
    if (field.options && !Array.from(field.options).some(opt => opt.value === value)) continue;
    if (id === 'home-opt-min' && !/^(?:[1-9][0-9]?|100)$/.test(value)) continue;
    field.value = value;
  }
}
function backupPreferences() {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([JSON.stringify(preferences())], {type:'application/json'}));
  link.download = 'clip-max-preferences.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
async function loadPreferences(input) {
  try {
    if (!input.files.length) return;
    if (input.files[0].size > 8192) throw Error();
    const data = JSON.parse(await input.files[0].text());
    if (!preferenceIds.some(id => typeof data[id] === 'string')) throw Error();
    applyPreferences(data);
    localStorage.setItem('studio-options', JSON.stringify(preferences()));
    showToast('Settings restored.', 'success');
  } catch { showToast('Choose a Clip Max settings file.', 'warning'); }
  finally { input.value = ''; }
}
try { applyPreferences(JSON.parse(localStorage.getItem('studio-options') || '{}')); }
catch { /* Defaults remain available if local storage is unavailable. */ }
for (const id of preferenceIds) document.getElementById(id).addEventListener('change', () => {
  localStorage.setItem('studio-options', JSON.stringify(preferences()));
});
