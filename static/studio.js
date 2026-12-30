    let currentView = 'HOME';
    let activeCreator = null;
    let chartInstance = null;
    let selectedClip = null;
    let currentParsedSubtitles = [];
    let isLooping = false;
    let allClipsData = [];
    let allCreatorsData = [];
    let activeWatcherTarget = '';
    let activeWatcherPlatform = 'twitch';
    let manualClipInterval = null;
    let subtitleLoadSeq = 0;
    let modalSubtitleSeq = 0;
    let lastModalTrigger = null;
    let activeYouTubeEmbedId = null;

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
    function switchView(viewName, creatorData = null, skipSelect = false) {
      if (currentView === 'STREAMER' && viewName !== 'STREAMER') {
        document.getElementById('stream-frame').removeAttribute('src');
        document.getElementById('clip-player').pause();
        activeYouTubeEmbedId = null;
      }
      currentView = viewName;
      if (viewName !== 'STREAMER') {
        const zone = document.getElementById(viewName === 'ALL' ? 'all-drop-zone' : 'drop-zone');
        const optionsDrawer = document.getElementById('options-drawer');
        const jobsBar = document.getElementById('active-jobs-bar');
        if (zone && optionsDrawer) zone.append(optionsDrawer);
        if (zone && jobsBar) {
          const anchor = (viewName === 'HOME' && zone.parentElement && zone.parentElement.className.includes('p-[1px]'))
            ? zone.parentElement
            : zone;
          anchor.parentElement.insertBefore(jobsBar, anchor.nextSibling);
          jobsBar.classList.toggle('mt-4', viewName === 'HOME');
        }
      }
      if (viewName === 'HOME') activeCreator = null;
      lastCreators = '';
      lastClipsSignature = '';
      const homeView = document.getElementById('view-home');
      const streamerView = document.getElementById('view-streamer');
      const homeBtn = document.getElementById('nav-btn-home');
      const allBtn = document.getElementById('nav-btn-all');

      const homeActiveClass = "w-full bg-white text-black font-bold px-4 py-2.5 rounded-xl flex items-center gap-3 text-xs tracking-tight transition cursor-pointer shadow-sm";
      const homeInactiveClass = "w-full bg-[#121216] hover:bg-[#18181d] text-neutral-300 font-medium px-4 py-2.5 rounded-xl flex items-center gap-3 text-xs transition cursor-pointer border border-white/[0.06] hover:border-white/10";
      const allActiveClass = "w-full bg-white text-black font-bold px-4 py-2 rounded-xl flex items-center justify-between text-xs tracking-tight transition cursor-pointer shadow-sm";
      const allInactiveClass = "w-full bg-[#121216] hover:bg-[#18181d] text-neutral-300 font-medium px-4 py-2 rounded-xl flex items-center justify-between text-xs transition cursor-pointer border border-white/[0.06] hover:border-white/10";

      if (viewName === 'HOME') {
        homeView.classList.remove('hidden');
        streamerView.classList.add('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = homeActiveClass;
        allBtn.className = allInactiveClass;
      } else if (viewName === 'STREAMER') {
        homeView.classList.add('hidden');
        streamerView.classList.remove('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = homeInactiveClass;
        allBtn.className = allInactiveClass;

        if (creatorData) {
          setupStreamerProfile(creatorData, skipSelect);
        }
        if (!chartInstance) initChart();
        requestAnimationFrame(() => chartInstance?.resize());
      } else if (viewName === 'ALL') {
        homeView.classList.add('hidden');
        streamerView.classList.add('hidden');
        const allVideosView = document.getElementById('view-all-videos');
        if (allVideosView) allVideosView.classList.remove('hidden');

        homeBtn.className = homeInactiveClass;
        allBtn.className = allActiveClass;
        activeCreator = 'ALL';
        renderAllVideosView();
      }
    }

    function extractCreatorDisplay(target) {
      const clean = (target || '').trim();
      const lower = clean.toLowerCase();
      if (lower.includes('youtube.com') || lower.includes('youtu.be')) {
        const m1 = clean.match(/[?&]v=([a-zA-Z0-9_-]{11})/);
        const m2 = clean.match(/(?:youtu\.be\/|\/live\/|\/embed\/)([a-zA-Z0-9_-]{11})/);
        if (m1) return { name: `youtube_${m1[1]}`, platform: 'youtube' };
        if (m2) return { name: `youtube_${m2[1]}`, platform: 'youtube' };
        const parts = clean.split('?')[0].split('/').filter(Boolean);
        const tail = (parts[parts.length - 1] === 'live' && parts.length >= 2) ? parts[parts.length - 2] : (parts[parts.length - 1] || 'YouTube');
        return { name: tail.replace(/^@/, '') || 'YouTube', platform: 'youtube' };
      }
      if (lower.includes('kick.com')) {
        const tail = clean.replace(/^https?:\/\/(?:www\.)?kick\.com\//i, '').split(/[/?#]/)[0].replace(/^[@#]/, '');
        return { name: tail || 'Kick', platform: 'kick' };
      }
      const tail = clean.replace(/^https?:\/\/(?:www\.)?twitch\.tv\//i, '').split(/[/?#]/)[0].replace(/^[@#]/, '');
      return { name: tail || 'Streamer', platform: 'twitch' };
    }

    function resolveCreatorMatch(target) {
      const t = (target || '').trim();
      const lower = t.toLowerCase();
      const parsed = extractCreatorDisplay(t);
      let matched = allCreatorsData.find(c =>
        (c.handle || '').toLowerCase() === lower ||
        c.name.toLowerCase() === lower ||
        extractCreatorDisplay(c.handle || c.name).name.toLowerCase() === parsed.name.toLowerCase()
      );
      if (!matched) {
        matched = { name: parsed.name, handle: t, platform: parsed.platform, avatar: `/static/avatars/default.svg` };
      }
      return matched;
    }

    function setupStreamerProfile(c, skipSelect = false) {
      activeCreator = c.name;
      activeWatcherTarget = c.handle || c.name;
      activeWatcherPlatform = c.platform || 'twitch';
      activeYouTubeEmbedId = null;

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

      updatePlayerEmbed(c.platform === 'upload' ? '' : (c.handle || c.name), c.platform);
      renderClipsList();

      if (!skipSelect) {
        // Immediately connect live chat velocity monitoring to this creator
        fetch('/api/creators/select', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: c.name, handle: c.handle || '', platform: c.platform || '' })
        }).then(() => pollStatus()).catch(e => console.error(e));
      }
    }

    // Home Card Action: Paste link and Click Make Clips -> Redirects to Streamer Profile & Starts
    async function makeClipsFromHome() {
      const link = document.getElementById('home-input-link').value.trim();
      const creatorDropdown = document.getElementById('home-select-creator').value;

      let target = link || creatorDropdown;
      if (!target) {
        showToast("Please paste a Twitch, YouTube or Kick link, or select a creator.", "warning");
        return;
      }

      const matchedCreator = resolveCreatorMatch(target);

      // 1. Redirect to Streamer View (skip parallel select call to avoid racing /api/start)
      switchView('STREAMER', matchedCreator, true);

      // 2. Start Watching automatically (embed already updated by switchView)
      startStreamerWatcher(target, true);
    }

    async function startStreamerWatcher(targetOverride = null, skipEmbed = false) {
      const target = targetOverride || activeWatcherTarget;
      if (!target) return;

      const minMsgs = parseInt(document.getElementById('home-opt-min').value, 10) || 5;
      const quality = document.getElementById('home-opt-quality').value || "720p60,720p,best";
      const model = document.getElementById('home-opt-model').value || "tiny";
      const layout = document.getElementById('home-opt-layout')?.value || "blur";

      if (!skipEmbed) {
        updatePlayerEmbed(target, activeWatcherPlatform);
      }

      try {
        const res = await fetch('/api/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            target: target,
            min_messages: minMsgs,
            quality: quality,
            whisper_model: model,
            layout: layout
          })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.detail || "Could not start stream monitor.", "error");
        } else if (data.message && data.message.toLowerCase().includes("offline")) {
          showToast(data.message, "warning");
        }
        pollStatus();
      } catch (err) {
        showToast("Error starting watcher: " + err, "error");
      }
    }

    async function stopWatcher(targetOverride = null) {
      const target = targetOverride || activeCreator;
      try {
        const res = await fetch('/api/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target: target })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(data.detail || "Could not stop monitor.", "error");
        }
        pollStatus();
      } catch (err) {
        showToast("Error stopping watcher: " + err, "error");
      }
    }

    // Manual Clipping Action: Works with 12s wait buffer feedback
    async function triggerManualClip() {
      const btn = document.getElementById('btn-manual-clip-streamer');
      const label = document.getElementById('label-clip-button');
      if (btn && btn.disabled) return;
      if (manualClipInterval) {
        clearInterval(manualClipInterval);
        manualClipInterval = null;
      }

      try {
        if (btn) btn.disabled = true;
        label.textContent = "Requesting Clip...";
        const res = await fetch('/api/clip-now', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target: activeCreator })
        });
        const data = await res.json().catch(() => ({}));

        if (!res.ok) {
          showToast(data.detail || "Manual clip failed.", "error");
          if (btn) btn.disabled = false;
          label.textContent = "Cut Clip (30s)";
          return;
        }

        // Live countdown visual feedback for 12 seconds buffer
        let countdown = 12;
        btn.classList.add('animate-pulse');
        manualClipInterval = setInterval(() => {
          countdown--;
          if (countdown > 0) {
            label.textContent = `Rendering 9:16 (${countdown}s buffer)...`;
          } else {
            clearInterval(manualClipInterval);
            manualClipInterval = null;
            btn.classList.remove('animate-pulse');
            if (btn) btn.disabled = false;
            label.textContent = "Clip Ready!";
            setTimeout(() => {
              label.textContent = "Cut Clip (30s)";
            }, 3000);
            pollStatus();
          }
        }, 1000);

      } catch (err) {
        showToast("Error triggering manual clip: " + err, "error");
        if (btn) btn.disabled = false;
        label.textContent = "Cut Clip (30s)";
      }
    }

    // Custom Range Recording Action (Point A to Point B)
    async function toggleCustomRecording() {
      const curCreatorObj = allCreatorsData.find(c => c.name.toLowerCase() === (activeCreator || '').toLowerCase());
      const isCustomRecActive = curCreatorObj ? curCreatorObj.is_custom_recording : false;

      if (!isCustomRecActive) {
        try {
          const res = await fetch('/api/custom-record/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: activeCreator })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) showToast(data.detail || "Could not start custom recording.", "error");
          else showToast(data.message || "Custom recording started.", "info");
          pollStatus();
        } catch (err) {
          showToast("Start custom rec error: " + err, "error");
        }
      } else {
        try {
          const res = await fetch('/api/custom-record/stop', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: activeCreator })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) showToast(data.detail || "Could not save custom recording.", "error");
          else showToast(data.message || "Custom recording queued!", "success");
          pollStatus();
        } catch (err) {
          showToast("Stop custom rec error: " + err, "error");
        }
      }
    }

    // Video File Upload Support (Drag & Drop or File Picker)
    async function handleFileUpload(event) {
      const file = event.target.files[0];
      if (!file) return;
      event.target.value = "";
      uploadVideoFile(file);
    }

    async function uploadVideoFile(file) {
      const extMatch = (file.name || '').toLowerCase().match(/\.[a-z0-9]+$/);
      const allowedExt = new Set(['.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v']);
      if (!file.size || file.size > 250 * 1024 * 1024) {
        showToast("Choose a non-empty video up to 250 MB.", "warning");
        return;
      }
      if (extMatch && !allowedExt.has(extMatch[0])) {
        showToast(`Unsupported video type '${extMatch[0]}'. Use MP4, MOV, MKV, WEBM, AVI, or M4V.`, "warning");
        return;
      }
      const selectId = currentView === 'ALL' ? 'all-select-creator' : 'home-select-creator';
      const selected = document.getElementById(selectId).value;
      const creator = allCreatorsData.find(c => (c.handle || c.name) === selected)?.name || 'uploads';
      const model = document.getElementById('home-opt-model').value || "tiny";
      const layout = document.getElementById('home-opt-layout')?.value || "blur";
      
      const formData = new FormData();
      formData.append("file", file);
      formData.append("creator", creator);
      formData.append("whisper_model", model);
      formData.append("layout", layout);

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
      let dragDepth = 0;
      dropZone.addEventListener('dragenter', (e) => {
        e.preventDefault();
        dragDepth++;
        dropZone.classList.add('ring-2', 'ring-indigo-400/70', 'bg-indigo-500/10');
      });
      dropZone.addEventListener('dragover', (e) => {
        e.preventDefault();
      });
      dropZone.addEventListener('dragleave', (e) => {
        e.preventDefault();
        dragDepth = Math.max(0, dragDepth - 1);
        if (dragDepth === 0) {
          dropZone.classList.remove('ring-2', 'ring-indigo-400/70', 'bg-indigo-500/10');
        }
      });
      dropZone.addEventListener('drop', (e) => {
        e.preventDefault();
        dragDepth = 0;
        dropZone.classList.remove('ring-2', 'ring-indigo-400/70', 'bg-indigo-500/10');
        const files = e.dataTransfer?.files;
        if (files && files.length > 0) uploadVideoFile(files[0]);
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

    function updateUI(data) {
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
      document.getElementById('all-videos-count-badge').textContent = allClipsData.length;
      const trashBadge = document.getElementById('trash-count-badge');
      if (trashBadge && data.trash_count !== undefined) {
        trashBadge.textContent = data.trash_count;
      }

      // Gemini & Local AI Indicator update
      if (data.ai_active_label) {
        updateAISummaryBadges(
          data.ai_provider,
          data.ai_active_label,
          Boolean(data.gemini_configured || (data.ai_provider && data.ai_provider !== 'builtin'))
        );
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
      const isCurRecording = curCreatorObj ? curCreatorObj.is_recording : data.is_running;

      if (isCurRecording) {
        streamerPill.className = "flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-red-950/80 text-red-200 border border-red-800 shadow-sm";
        streamerPill.innerHTML = `<span class="w-2 h-2 rounded-full bg-red-500 animate-ping"></span><span class="font-bold">RECORDING #${escapeHtml(activeCreator)}</span>`;
        btnStart.classList.add('hidden');
        btnStop.classList.remove('hidden');
        liveDot.className = "w-2 h-2 rounded-full bg-red-500 animate-pulse";

        const hrs = String(Math.floor(data.elapsed_seconds / 3600)).padStart(2, '0');
        const mins = String(Math.floor((data.elapsed_seconds % 3600) / 60)).padStart(2, '0');
        const secs = String(data.elapsed_seconds % 60).padStart(2, '0');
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

      // Activate YouTube live embed automatically once @Channel/live resolves to a broadcast ID
      if (
        currentView === 'STREAMER'
        && data.platform === 'youtube'
        && data.youtube_video_id
        && (data.target_name || '').toLowerCase() === (activeCreator || '').toLowerCase()
        && activeYouTubeEmbedId !== data.youtube_video_id
      ) {
        updatePlayerEmbed(`https://www.youtube.com/watch?v=${data.youtube_video_id}`, 'youtube');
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
      if (!chartInstance) initChart();
      if (chartInstance) {
        if (data.bucket_history && data.bucket_history.length > 0) {
          chartInstance.data.labels = data.bucket_history.map(b => b.time);
          chartInstance.data.datasets[0].data = data.bucket_history.map(b => b.count);
          chartInstance.data.datasets[0].backgroundColor = data.bucket_history.map(b => 
            b.is_spike ? 'rgba(255, 255, 255, 1)' : (b.is_live ? 'rgba(212, 212, 216, 0.95)' : 'rgba(255, 255, 255, 0.8)')
          );
          chartInstance.data.datasets[1].data = data.bucket_history.map(b => b.median);
          chartInstance.data.datasets[2].data = data.bucket_history.map(b => b.threshold);
        } else {
          chartInstance.data.labels = [];
          chartInstance.data.datasets[0].data = [];
          chartInstance.data.datasets[1].data = [];
          chartInstance.data.datasets[2].data = [];
        }
        chartInstance.update();
      }

      // Live Chat Badge update
      const liveChan = document.getElementById('chat-live-channel');
      if (liveChan) {
        const plat = (data.platform || 'TWITCH').toUpperCase();
        const target = data.target_name || activeCreator || 'LIVE';
        liveChan.textContent = `${plat}: #${target}`;
      }

      // 4. Log Box (only re-render on change; preserve manual scroll up)
      const logBox = document.getElementById('log-box');
      if (logBox && data.logs && data.logs.length > 0) {
        const logsSig = JSON.stringify(data.logs);
        if (logBox.dataset.sig !== logsSig) {
          const nearBottom = (logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight) < 28;
          logBox.dataset.sig = logsSig;
          logBox.innerHTML = data.logs.map(l => `<div class="leading-relaxed">${escapeHtml(l)}</div>`).join('');
          if (nearBottom) logBox.scrollTop = logBox.scrollHeight;
        }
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
          <div class="flex items-center justify-between px-2 py-1.5 rounded-xl text-sm font-medium transition group ${activeClass}">
            <button type="button" onclick="onSidebarCreatorClick(${handlerArgument(c.name)})"
              class="flex-1 flex items-center justify-between gap-2 overflow-hidden text-left cursor-pointer bg-transparent border-0 p-0.5">
              <span class="flex items-center gap-2.5 overflow-hidden">
                <span class="relative shrink-0">
                  <img src="${escapeHtml(c.avatar)}" alt="${escapeHtml(c.name)} avatar" onerror="this.onerror=null;this.src='/static/avatars/default.svg'"
                    class="w-7 h-7 rounded-full object-cover shrink-0 border ${c.is_recording ? 'border-red-500 ring-2 ring-red-500 animate-pulse' : (c.is_live ? 'border-red-500 ring-2 ring-red-500/40' : 'border-neutral-800')}" />
                  ${c.is_recording ? `
                    <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full animate-ping"></span>
                    <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full"></span>
                  ` : (c.is_live ? `
                    <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full animate-ping"></span>
                    <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full"></span>
                  ` : '')}
                </span>
                <span class="truncate text-xs font-semibold">${escapeHtml(c.name)}</span>
              </span>
              <span class="flex items-center gap-1.5 shrink-0">
                ${c.is_custom_recording ? `
                  <span class="bg-neutral-800 text-neutral-300 font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-neutral-700" title="Custom recording in progress">
                    REC-SEG
                  </span>
                ` : ''}
                ${c.is_recording ? `
                  <span class="bg-red-600 text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono" title="Recording &amp; clipping in progress">
                    REC
                  </span>
                ` : (c.is_live ? `
                  <span class="bg-[#ef233c] text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-red-400/50">
                    LIVE
                  </span>
                ` : '')}
                ${c.clip_count > 0 ? `<span class="text-[10px] font-mono font-bold text-neutral-400 bg-white/5 border border-white/10 px-1.5 py-0.5 rounded">${c.clip_count}</span>` : ''}
              </span>
            </button>
            <button type="button" aria-label="Remove ${escapeHtml(c.name)}" onclick="removeCreator(${handlerArgument(c.name)})"
              title="Remove creator"
              class="opacity-0 group-hover:opacity-100 ml-1 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer shrink-0">
              <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
            </button>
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
          <option value="${escapeHtml(c.handle || c.name)}" ${cur === (c.handle || c.name) ? 'selected' : ''}>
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

    let lastClipsSignature = '';
    function renderClipsList() {
      const clipsList = document.getElementById('clips-list');
      const countBadge = document.getElementById('filtered-count-badge');
      if (!clipsList) return;

      const filtered = (!activeCreator || activeCreator === 'ALL')
        ? allClipsData
        : allClipsData.filter(c => c.streamer.toLowerCase() === activeCreator.toLowerCase());

      if (countBadge) countBadge.textContent = filtered.length;

      const sig = JSON.stringify([activeCreator, selectedClip, filtered.map(c => [c.url, c.headline, c.has_srt, c.size_mb])]);
      if (sig === lastClipsSignature) return;
      lastClipsSignature = sig;

      if (filtered.length === 0) {
        clipsList.innerHTML = `<div class="text-center py-6 text-xs text-neutral-500">No clips found for ${escapeHtml(activeCreator || 'this creator')}.</div>`;
        return;
      }

      clipsList.innerHTML = filtered.map(c => `
        <div role="button" tabindex="0" onkeydown="if(event.target===this && ['Enter',' '].includes(event.key)){event.preventDefault();this.click()}"
          onclick="playClip(${handlerArgument(c.url)}, ${handlerArgument(c.srt_url || '')}, ${handlerArgument(c.name)}, ${handlerArgument(c.headline || '')})"
          class="p-2.5 rounded-lg border border-neutral-800/80 hover:border-neutral-600 bg-[#121215] hover:bg-[#18181c] transition flex items-center justify-between cursor-pointer group text-left">
          <div class="truncate pr-2">
            <div class="text-xs font-medium text-neutral-200 truncate group-hover:text-white">${escapeHtml(c.name)}</div>
            <div class="text-[10px] text-neutral-500 font-mono mt-0.5">${escapeHtml(c.streamer)} &bull; ${c.created_at} &bull; ${c.size_mb} MB ${c.has_srt ? '&bull; <span class="text-neutral-300 font-semibold">SRT</span>' : ''}</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button type="button" aria-label="Delete ${escapeHtml(c.name)}" onclick="event.stopPropagation(); deleteSingleClip(${handlerArgument(c.url)})" title="Delete clip" class="opacity-0 group-hover:opacity-100 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer">
              <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
            </button>
            <span class="text-xs text-neutral-500 group-hover:text-white font-mono transition">&rarr;</span>
          </div>
        </div>
      `).join('');
    }

    async function playClip(videoUrl, srtUrl, clipName, headline = null) {
      selectedClip = videoUrl;
      const loadToken = ++subtitleLoadSeq;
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
      player.src = videoUrl;
      player.loop = isLooping;
      player.classList.remove('hidden');
      placeholder.classList.add('hidden');
      replayBar.classList.remove('hidden');
      actions.classList.remove('hidden');

      const found = allClipsData.find(c => c.url === videoUrl || c.name === clipName);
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
        loadSubtitles(srtUrl, loadToken);
      } else {
        btnSrt.classList.add('hidden');
      }

      try {
        await player.play();
        document.getElementById('main-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('main-play-icon').textContent = "▶";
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
      if (!Number.isFinite(player.duration) || player.duration <= 0) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleLoop() {
      const player = document.getElementById('clip-player');
      isLooping = !isLooping;
      player.loop = isLooping;
      const btn = document.getElementById('btn-player-loop');
      if (btn) btn.setAttribute('aria-pressed', String(isLooping));
      if (isLooping) {
        btn.className = "text-white font-bold transition p-1 cursor-pointer scale-110";
      } else {
        btn.className = "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
      }
    }

    function prevClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.url === selectedClip || c.name === selectedClip);
      if (idx <= 0) idx = list.length - 1;
      else idx -= 1;
      const c = list[idx];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function nextClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.url === selectedClip || c.name === selectedClip);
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
        : allClipsData.filter(c => c.streamer.toLowerCase() === activeCreator.toLowerCase());
    }

    function formatSeconds(sec) {
      if (isNaN(sec) || !Number.isFinite(sec)) return "0:00";
      const m = Math.floor(sec / 60);
      const s = Math.floor(sec % 60);
      return `${m}:${String(s).padStart(2, '0')}`;
    }

    async function loadSubtitles(srtUrl, loadToken = subtitleLoadSeq) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok || loadToken !== subtitleLoadSeq) return;
        const srtText = await res.text();
        if (loadToken === subtitleLoadSeq) {
          currentParsedSubtitles = parseSRT(srtText);
        }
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
          const timeLine = lines.find(l => l.includes('-->')) || null;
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
      const ms = parseInt(m[4].padEnd(3, '0').slice(0, 3), 10);
      return parseInt(m[1], 10) * 3600 + parseInt(m[2], 10) * 60 + parseInt(m[3], 10) + ms / 1000;
    }

    function updatePlayerEmbed(target, platformHint = '') {
      const frame = document.getElementById('stream-frame');
      const placeholder = document.getElementById('stream-placeholder');
      const t = (target || '').trim();
      frame.removeAttribute('src');
      frame.classList.add('hidden');
      placeholder.classList.remove('hidden');
      placeholder.innerHTML = `<p class="text-xs text-neutral-400">Click <strong class="text-white">Start Monitor</strong> above to connect live stream.</p>`;
      if (!t) return;

      const plat = (platformHint || '').toLowerCase();
      const isYt = plat === 'youtube' || t.toLowerCase().includes("youtube.com") || t.toLowerCase().includes("youtu.be");
      const isKick = plat === 'kick' || t.toLowerCase().includes("kick.com");

      if (isYt) {
        let vidId = null;
        const m1 = t.match(/[?&]v=([a-zA-Z0-9_-]{11})/);
        const m2 = t.match(/(?:youtu\.be\/|\/live\/|\/embed\/)([a-zA-Z0-9_-]{11})/);
        if (m1) vidId = m1[1];
        else if (m2) vidId = m2[1];

        if (!vidId) {
          placeholder.innerHTML = `<p class="text-xs text-neutral-400">Live video preview loads once YouTube broadcast is active, or paste a watch URL.</p>`;
          return;
        }
        activeYouTubeEmbedId = vidId;
        frame.src = `https://www.youtube.com/embed/${vidId}?autoplay=1`;
      } else if (isKick) {
        const clean = t.replace(/^https?:\/\/(?:www\.)?kick\.com\//i, '').split(/[/?#]/)[0].replace(/^[@#]/, '');
        if (!clean) return;
        frame.src = `https://player.kick.com/${encodeURIComponent(clean)}`;
      } else {
        const clean = t.replace(/^https?:\/\/(?:www\.)?twitch\.tv\//i, '').split(/[/?#]/)[0].replace(/^[@#]/, '');
        if (!clean) return;
        frame.src = `https://player.twitch.tv/?channel=${encodeURIComponent(clean)}&parent=${location.hostname}&muted=true`;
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
      lastModalTrigger = document.activeElement;
      const nameEl = document.getElementById('modal-input-name');
      const handleEl = document.getElementById('modal-input-handle');
      const platEl = document.getElementById('modal-select-platform');
      if (nameEl) nameEl.value = '';
      if (handleEl) handleEl.value = '';
      if (platEl) platEl.value = 'twitch';
      document.getElementById('modal-new-creator').classList.remove('hidden');
      if (nameEl) nameEl.focus();
    }

    function closeNewCreatorModal() {
      document.getElementById('modal-new-creator').classList.add('hidden');
      if (lastModalTrigger && typeof lastModalTrigger.focus === 'function') {
        lastModalTrigger.focus();
        lastModalTrigger = null;
      }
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
          onSidebarCreatorClick(name);
        } else {
          showToast(data.detail || 'Could not add creator', "error");
        }
      } catch (err) {
        showToast("Connection error adding creator: " + err, "error");
      }
    }

    async function removeCreator(name) {
      if (!name) return;
      allCreatorsData = allCreatorsData.filter(c => c.name.toLowerCase() !== name.toLowerCase());
      updateSidebarCreators(allCreatorsData);
      if (activeCreator && activeCreator.toLowerCase() === name.toLowerCase()) {
        switchView('HOME');
      }

      try {
        const res = await fetch(`/api/creators/${encodeURIComponent(name)}`, {
          method: 'DELETE'
        });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || `Could not remove '${name}'.`, "error");
        }
        pollStatus();
      } catch (err) {
        showToast("Error removing creator: " + err, "error");
        pollStatus();
      }
    }

    function removeCurrentCreator() {
      if (activeCreator && activeCreator !== 'ALL') {
        removeCreator(activeCreator);
      }
    }

    async function deleteSessionVideos(streamerName) {
      if (!streamerName) return;
      allSessionsData = allSessionsData.filter(s => s.streamer.toLowerCase() !== streamerName.toLowerCase());
      renderAllVideosView();

      try {
        const res = await fetch(`/api/videos/session/${encodeURIComponent(streamerName)}`, {
          method: 'DELETE'
        });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || `Could not delete videos for '${streamerName}'.`, "error");
        }
        pollStatus();
      } catch (err) {
        showToast("Error deleting video list: " + err, "error");
        pollStatus();
      }
    }

    async function deleteSingleClip(clipUrl) {
      if (!clipUrl) return;
      allClipsData = allClipsData.filter(c => c.url !== clipUrl);
      allSessionsData.forEach(s => {
        if (s.clips) {
          s.clips = s.clips.filter(c => c.url !== clipUrl);
          s.clip_count = s.clips.length;
        }
      });
      renderClipsList();
      renderAllVideosView();

      try {
        const res = await fetch(`/api/clips/${encodeURIComponent(clipUrl)}`, {
          method: 'DELETE'
        });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || "Could not delete clip.", "error");
        }
        pollStatus();
      } catch (err) {
        showToast("Error deleting clip: " + err, "error");
        pollStatus();
      }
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

    function renderAllVideosView() {
      const container = document.getElementById('all-sessions-container');
      if (!container) return;

      if (!allSessionsData || allSessionsData.length === 0) {
        container.innerHTML = `
          <div class="text-center py-16 glass-card rounded-2xl border border-white/10">
            <p class="text-sm font-semibold text-white">No recorded broadcast sessions yet.</p>
            <p class="text-xs text-neutral-500 mt-1">Paste a stream link above or start monitoring creators to generate clips.</p>
          </div>
        `;
        return;
      }

      container.innerHTML = allSessionsData.map(session => {
        const firstClip = (session.clips && session.clips[0]) ? session.clips[0] : null;
        const previewUrl = session.recording_url || (firstClip ? firstClip.url : '');
        const previewSrt = session.recording_url ? '' : (firstClip ? (firstClip.srt_url || '') : '');
        const previewDur = session.recording_url ? (session.duration || '—') : (firstClip ? (firstClip.duration_str || '—') : '—');
        const updatedStr = firstClip && firstClip.modified ? new Date(firstClip.modified * 1000).toLocaleDateString() : '—';
        return `
        <div class="glass-card rounded-3xl p-5 shadow-2xl space-y-4 border border-white/10">
          
          <!-- Session Header Card (Cinematic Studio Header) -->
          <div class="bg-black/50 rounded-2xl border border-white/[0.08] p-3.5 shadow-lg flex flex-wrap gap-2 items-center justify-between">
            <div class="flex items-center gap-4 overflow-hidden">
              <div role="button" tabindex="0" onkeydown="if(event.target===this && ['Enter',' '].includes(event.key)){event.preventDefault();this.click()}"
                   class="relative w-32 md:w-40 aspect-video rounded-xl bg-neutral-900 overflow-hidden shrink-0 shadow-md cursor-pointer group border border-white/10"
                   onclick="if(${handlerArgument(previewUrl)}) openReviewModal(${handlerArgument(previewUrl)}, ${handlerArgument(previewSrt)}, ${handlerArgument(session.title)})">
                <img src="${escapeHtml(session.thumb)}" alt="${escapeHtml(session.title)} thumbnail" onerror="this.onerror=null;this.src='/static/avatars/default.svg'" class="w-full h-full object-cover group-hover:scale-105 transition" />
                ${session.is_live ? `
                  <span class="absolute top-1.5 left-1.5 bg-[#ef233c] text-white font-black text-[9px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow z-10 animate-pulse border border-red-400/50">
                    LIVE
                  </span>
                ` : ''}
                <span class="absolute bottom-1 right-1 bg-black/85 text-white font-mono text-[10px] font-bold px-1.5 py-0.5 rounded shadow border border-white/10">
                  ${escapeHtml(previewDur)}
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
                  ${escapeHtml(session.category)} &bull; ${session.clip_count} clips &bull; Updated ${updatedStr}
                </p>
              </div>
            </div>

            <!-- Header Action Icons -->
            <div class="flex items-center gap-2.5 text-neutral-400 shrink-0">
              ${session.recording_url ? `<a href="${escapeHtml(session.recording_url)}" download title="Download full recording" class="text-xs text-neutral-300">Download recording</a>` : ''}
              <button type="button" aria-label="Delete session videos for ${escapeHtml(session.streamer)}" onclick="deleteSessionVideos(${handlerArgument(session.streamer)})" title="Delete video list (keeps creator)" class="p-2 hover:text-rose-400 hover:bg-white/10 rounded-xl transition cursor-pointer">
                <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
              </button>
            </div>
          </div>

          <!-- Horizontal Grid of 9:16 Shorts Cards (Cinematic Studio Cards) -->
          <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3.5">
            ${(session.clips || []).map(c => `
              <div role="button" tabindex="0" onkeydown="if(event.target===this && ['Enter',' '].includes(event.key)){event.preventDefault();this.click()}"
                onclick="openReviewModal(${handlerArgument(c.url)}, ${handlerArgument(c.srt_url || '')}, ${handlerArgument(c.headline || session.streamer.toUpperCase())})"
                class="aspect-[9/16] rounded-2xl overflow-hidden relative shadow-lg hover:shadow-[0_0_25px_rgba(255,255,255,0.15)] border border-white/10 cursor-pointer group bg-black transition-all hover:scale-[1.03]">
                
                <!-- 9:16 Background Video with Blurred Extension -->
                <video src="${escapeHtml(c.url)}" playsinline muted preload="metadata" class="w-full h-full object-contain pointer-events-none"></video>

                <!-- Top-Right Duration Badge (e.g. 0:17) -->
                <div class="absolute top-2.5 right-2.5 z-10 pointer-events-none">
                  <span class="bg-black/90 text-white border border-white/20 font-bold text-[10px] px-2 py-0.5 rounded-md shadow-md font-mono">
                    ${escapeHtml(c.duration_str || '0:30')}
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

                <!-- Hover Delete Single Video Button -->
                <button type="button" aria-label="Delete clip ${escapeHtml(c.name)}" onclick="event.stopPropagation(); deleteSingleClip(${handlerArgument(c.url)})" title="Delete this video" class="absolute bottom-2.5 right-2.5 z-30 opacity-0 group-hover:opacity-100 p-1.5 bg-black/80 hover:bg-red-600 text-white rounded-lg transition shadow-md cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
                </button>

              </div>
            `).join('')}
          </div>

        </div>
      `;
      }).join('');
    }

    async function makeClipsFromAllVideos() {
      const link = document.getElementById('all-input-link').value.trim();
      const creatorDropdown = document.getElementById('all-select-creator').value;
      const target = link || creatorDropdown;

      if (!target) {
        showToast("Paste a stream link or select a creator.", "warning");
        return;
      }

      const matchedCreator = resolveCreatorMatch(target);
      switchView('STREAMER', matchedCreator, true);
      startStreamerWatcher(target, true);
    }

    // Modal Review Controls
    let currentModalVideoUrl = '';

    async function openReviewModal(videoUrl, srtUrl, headline) {
      if (!videoUrl) return;
      lastModalTrigger = document.activeElement;
      currentModalVideoUrl = videoUrl;
      const isFullRecording = videoUrl.startsWith('/rec/');
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      const title = document.getElementById('modal-review-title');
      const headerTitle = document.getElementById('modal-header-title');
      const subOverlay = document.getElementById('modal-sub-overlay');
      const dlVideo = document.getElementById('btn-modal-dl-video');
      const dlSrt = document.getElementById('btn-modal-dl-srt');
      const burnBtn = document.getElementById('btn-modal-burn-export');
      const trimCard = document.getElementById('trim-start-sec')?.closest('.p-2\\.5');
      const delBtn = modal?.querySelector('button[onclick="deleteModalClip()"]');

      title.textContent = headline || "Clip Review";
      headerTitle.textContent = headline || "CLIP PREVIEW";
      dlVideo.href = videoUrl;

      if (trimCard) trimCard.classList.toggle('hidden', isFullRecording);
      if (burnBtn) burnBtn.classList.toggle('hidden', isFullRecording);
      if (delBtn) delBtn.classList.toggle('hidden', isFullRecording);

      const loadToken = ++modalSubtitleSeq;
      modalParsedSubs = [];
      subOverlay.classList.add('hidden');
      if (srtUrl) {
        dlSrt.href = srtUrl;
        dlSrt.classList.remove('hidden');
        loadModalSubtitles(srtUrl, loadToken);
      } else {
        dlSrt.classList.add('hidden');
      }

      player.src = videoUrl;
      player.loop = modalLooping;
      modal.classList.remove('hidden');
      modal.querySelector('button')?.focus();

      try {
        await player.play();
        document.getElementById('modal-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('modal-play-icon').textContent = "▶";
      }

      player.onloadedmetadata = () => {
        const dur = player.duration || 0;
        document.getElementById('modal-time-dur').textContent = formatSeconds(dur);
        document.getElementById('modal-seek').value = 0;
        const startEl = document.getElementById('trim-start-sec');
        const endEl = document.getElementById('trim-end-sec');
        const trimFb = document.getElementById('trim-feedback');
        if (startEl) startEl.value = '0';
        if (endEl && dur > 0) endEl.value = dur.toFixed(1);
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
    }

    function closeReviewModal() {
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      if (player) {
        player.pause();
        player.removeAttribute('src');
        player.load();
      }
      modal.classList.add('hidden');
      if (lastModalTrigger && typeof lastModalTrigger.focus === 'function') {
        lastModalTrigger.focus();
        lastModalTrigger = null;
      }
    }

    function setTrimPoint(which) {
      const player = document.getElementById('modal-video-player');
      if (!player) return;
      const cur = (player.currentTime || 0).toFixed(1);
      const el = document.getElementById(which === 'start' ? 'trim-start-sec' : 'trim-end-sec');
      if (el) el.value = cur;
    }

    async function trimModalClip() {
      if (!currentModalVideoUrl) return;
      const startSec = parseFloat(document.getElementById('trim-start-sec')?.value || '0');
      const endSec = parseFloat(document.getElementById('trim-end-sec')?.value || '0');
      const btn = document.getElementById('btn-modal-trim-save');
      const fb = document.getElementById('trim-feedback');
      if (isNaN(startSec) || isNaN(endSec) || endSec - startSec < 0.5) {
        if (fb) {
          fb.textContent = 'End must be >= 0.5s after Start';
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
          openReviewModal(data.clip_url, data.srt_url || '', document.getElementById('modal-header-title')?.textContent || 'Trimmed Clip');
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
            include_subtitles: true
          })
        });
        const data = await res.json();
        if (res.ok && data.download_url) {
          showToast("Export ready! Downloading captioned MP4...", "success");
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
      const urlToDelete = currentModalVideoUrl;
      closeReviewModal();

      allClipsData = allClipsData.filter(c => c.url !== urlToDelete);
      allSessionsData.forEach(s => {
        if (s.clips) {
          s.clips = s.clips.filter(c => c.url !== urlToDelete);
          s.clip_count = s.clips.length;
        }
      });
      renderClipsList();
      renderAllVideosView();

      try {
        const res = await fetch(`/api/clips/${encodeURIComponent(urlToDelete)}`, {
          method: 'DELETE'
        });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          showToast(data.detail || "Could not delete clip.", "error");
        }
        pollStatus();
      } catch (err) {
        showToast("Error deleting clip: " + err, "error");
        pollStatus();
      }
    }

    async function loadModalSubtitles(srtUrl, loadToken = modalSubtitleSeq) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok || loadToken !== modalSubtitleSeq) return;
        const srtText = await res.text();
        if (loadToken === modalSubtitleSeq) {
          modalParsedSubs = parseSRT(srtText);
        }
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
      if (!Number.isFinite(player.duration) || player.duration <= 0) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleModalLoop() {
      const player = document.getElementById('modal-video-player');
      modalLooping = !modalLooping;
      player.loop = modalLooping;
      const btn = document.getElementById('btn-modal-loop');
      if (btn) btn.setAttribute('aria-pressed', String(modalLooping));
      btn.className = modalLooping
        ? "text-white font-bold transition p-1 cursor-pointer scale-110"
        : "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
    }

    // ==========================================================
    // Universal AI Engine Management (Single Place for All Types)
    // ==========================================================
    let currentAIProvider = 'ollama';
    let hasSavedAISecret = false;
    let detectDebounceTimer = null;

    function openGeminiModal() {
      lastModalTrigger = document.activeElement;
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.remove('hidden');
      const fb = document.getElementById('universal-feedback');
      if (fb) fb.classList.add('hidden');
      loadAISettings();
      const inp = document.getElementById('modal-input-universal-link');
      if (inp) inp.focus();
    }

    function closeGeminiModal() {
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.add('hidden');
      if (lastModalTrigger && typeof lastModalTrigger.focus === 'function') {
        lastModalTrigger.focus();
        lastModalTrigger = null;
      }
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
        inp.placeholder = 'Paste your Gemini API key (starts with AIza...)';
        inp.focus();
        renderDetectionUI({
          provider: 'gemini',
          type_label: 'Google Gemini Cloud',
          type_badge: 'Gemini API',
          color: 'indigo',
          endpoint: 'https://generativelanguage.googleapis.com',
          model: 'gemini-1.5-flash',
          description: 'Paste your Google Gemini API key (AIza...) above.'
        });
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
      clearTimeout(detectDebounceTimer);
      detectDebounceTimer = setTimeout(async () => {
        await runClientAIDetection(val.trim());
      }, 150);
    }

    async function runClientAIDetection(val) {
      try {
        const res = await fetch('/api/settings/ai/detect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ api_link: val })
        });
        if (res.ok) {
          const data = await res.json();
          renderDetectionUI(data.detection);
        }
      } catch (e) {
        const isOllama = val.includes(':11434') || val.toLowerCase().includes('ollama');
        const isGemini = val.startsWith('AIza') || val.includes('googleapis.com') || (val.toLowerCase().includes('gemini') && !val.startsWith('http'));
        const isOffline = !val || val.toLowerCase() === 'builtin';

        renderDetectionUI({
          provider: isOffline ? 'builtin' : (isOllama ? 'ollama' : (isGemini ? 'gemini' : 'openai_compat')),
          type_label: isOffline ? 'Built-in Offline Engine' : (isOllama ? 'Local Ollama LLM' : (isGemini ? 'Google Gemini Cloud' : 'OpenAI / Custom')),
          type_badge: isOffline ? 'OFFLINE' : (isOllama ? 'LOCAL' : (isGemini ? 'GEMINI' : 'API')),
          color: isOffline ? 'neutral' : (isOllama ? 'emerald' : (isGemini ? 'indigo' : 'sky')),
          endpoint: val,
          model: isOllama ? 'gemma2:9b' : (isGemini ? 'gemini-1.5-flash' : 'default'),
          description: isOffline ? 'Zero network, instant rule-based viral title generation.' : `Target link detected: ${val}`
        });
      }
    }

    function renderDetectionUI(det, preferredModel = '') {
      const title = document.getElementById('detect-provider-title');
      const badge = document.getElementById('detect-provider-badge');
      const desc = document.getElementById('detect-provider-desc');
      const dot = document.getElementById('detect-status-dot');
      const chip = document.getElementById('header-engine-chip');
      const pill = document.getElementById('universal-active-pill');
      const modelSelect = document.getElementById('universal-select-model');
      const modelCount = document.getElementById('model-count-label');
      const customInp = document.getElementById('universal-custom-model');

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
      if (desc) desc.textContent = det.description || `Model: ${preferredModel || det.model || 'auto'}`;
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

      if (modelSelect) {
        const chosen = preferredModel || det.model || '';
        if (det.provider === 'ollama') {
          const modelsList = (det.models && det.models.length > 0) ? [...det.models] : ['gemma2:9b'];
          if (chosen && !modelsList.includes(chosen)) modelsList.unshift(chosen);
          modelSelect.innerHTML = modelsList.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
          modelSelect.value = chosen || modelsList[0];
          if (modelCount) modelCount.textContent = `${modelsList.length} Local Model(s)`;
        } else if (det.provider === 'gemini') {
          const opts = ['gemini-1.5-flash', 'gemini-2.0-flash', 'gemini-1.5-pro'];
          if (chosen && !opts.includes(chosen)) opts.unshift(chosen);
          modelSelect.innerHTML = opts.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
          modelSelect.value = chosen || opts[0];
          if (modelCount) modelCount.textContent = "Google Cloud";
        } else if (det.provider === 'openai_compat') {
          const opts = [det.model || 'gpt-4o-mini', 'meta-llama/llama-3.3-70b-instruct', 'llama-3.3-70b-versatile', 'local-model'];
          if (chosen && !opts.includes(chosen)) opts.unshift(chosen);
          const unique = [...new Set(opts)];
          modelSelect.innerHTML = unique.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
          modelSelect.value = chosen || unique[0];
          if (modelCount) modelCount.textContent = "OpenAI Compatible";
        } else {
          modelSelect.innerHTML = `<option value="rule-based" selected>Rule-Based Offline Heuristics</option>`;
          if (modelCount) modelCount.textContent = "Zero Network";
        }
        if (customInp) customInp.value = '';
      }
    }

    function onModelSelectChange(val) {
      const customInp = document.getElementById('universal-custom-model');
      if (customInp && val) customInp.placeholder = `Override '${val}'...`;
    }

    async function testUniversalAI() {
      const inp = document.getElementById('modal-input-universal-link');
      const modelSelect = document.getElementById('universal-select-model');
      const customInp = document.getElementById('universal-custom-model');
      const fb = document.getElementById('universal-feedback');
      const btn = document.getElementById('btn-detect-test');

      const rawLink = inp ? inp.value.trim() : '';
      const model = (customInp && customInp.value.trim()) ? customInp.value.trim() : (modelSelect ? modelSelect.value : '');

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
      const modelSelect = document.getElementById('universal-select-model');
      const customInp = document.getElementById('universal-custom-model');
      const fb = document.getElementById('universal-feedback');
      const saveBtn = document.getElementById('btn-universal-save');

      const typedLink = inp ? inp.value.trim() : '';
      const rawLink = overrideLink !== null ? overrideLink : ((typedLink === '' && !hasSavedAISecret) ? 'builtin' : typedLink);
      const model = (customInp && customInp.value.trim()) ? customInp.value.trim() : (modelSelect ? modelSelect.value : '');

      fb.className = "p-3 rounded-xl text-xs font-mono bg-indigo-500/10 text-indigo-300 border border-indigo-500/30";
      fb.textContent = "Connecting and saving AI engine...";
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
          if (inp && hasSavedAISecret && rawLink !== 'builtin') {
            inp.value = '';
          }
          loadAISettings();
          setTimeout(() => closeGeminiModal(), 1100);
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
      hasSavedAISecret = false;
      clearUniversalInput();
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
      try {
        const res = await fetch('/api/settings/ai');
        if (!res.ok) return;
        const data = await res.json();
        
        currentAIProvider = data.provider || 'ollama';
        hasSavedAISecret = Boolean(data.has_saved_secret);

        const inp = document.getElementById('modal-input-universal-link');
        if (inp) {
          if (hasSavedAISecret) {
            inp.value = '';
            inp.placeholder = `Saved: ${data.masked_link || '••••••••'} (paste new key to replace)`;
          } else if (!inp.value && data.masked_link) {
            inp.value = data.masked_link;
          }
        }

        const savedModel = (currentAIProvider === 'gemini')
          ? data.gemini_model
          : (currentAIProvider === 'ollama' ? data.local_model : (currentAIProvider === 'openai_compat' ? data.model : ''));
        if (data.detection) {
          renderDetectionUI(data.detection, savedModel);
        } else if (data.masked_link) {
          runClientAIDetection(data.masked_link);
        }

        const label = (currentAIProvider === 'gemini')
          ? (data.gemini_has_key ? `Gemini (${(data.gemini_model || '').replace('gemini-', '')})` : "Add Gemini Key")
          : (currentAIProvider === 'ollama' ? `Local (${data.local_model || 'gemma2:9b'})` : (currentAIProvider === 'openai_compat' ? `AI (${data.model || 'API'})` : "Built-in Offline"));
        
        updateAISummaryBadges(currentAIProvider, label, hasSavedAISecret || data.gemini_has_key || (data.masked_link && data.masked_link.length > 5));
      } catch (err) {
        console.error("AI settings load error:", err);
      }
    }

    let statusPollHandle = null;

    // ==========================================================
    // Trash & Undo Recovery
    // ==========================================================
    function openTrashModal() {
      lastModalTrigger = document.activeElement;
      const m = document.getElementById('modal-trash');
      if (m) {
        m.classList.remove('hidden');
        m.querySelector('button')?.focus();
      }
      loadTrashItems();
      loadTrashStorageStats();
    }

    async function loadTrashStorageStats() {
      const note = document.getElementById('trash-storage-note');
      if (!note) return;
      try {
        const res = await fetch('/api/storage/stats');
        if (!res.ok) return;
        const data = await res.json();
        const st = data.stats;
        if (st) {
          note.textContent = `Clips: ${st.clips_mb} MB • Raw recordings: ${st.recordings_mb} MB • Trash: ${st.trash_mb} MB (Auto-clean: ${st.retention_rec_hours}h rec / ${st.retention_trash_days}d trash).`;
        }
      } catch (err) {}
    }

    function closeTrashModal() {
      const m = document.getElementById('modal-trash');
      if (m) m.classList.add('hidden');
      if (lastModalTrigger && typeof lastModalTrigger.focus === 'function') {
        lastModalTrigger.focus();
        lastModalTrigger = null;
      }
    }

    async function loadTrashItems() {
      const listEl = document.getElementById('trash-items-list');
      if (!listEl) return;
      listEl.innerHTML = `<div class="text-xs text-neutral-500 py-6 text-center">Loading Trash...</div>`;
      try {
        const res = await fetch('/api/trash');
        if (!res.ok) return;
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

    async function restoreTrashItem(trashId) {
      try {
        const res = await fetch(`/api/trash/restore/${encodeURIComponent(trashId)}`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) showToast(data.detail || 'Could not restore clip.', 'error');
        else showToast(data.message || 'Clip restored.', 'success');
      } catch (err) {
        showToast('Restore failed: ' + err, 'error');
      }
      await loadTrashItems();
      pollStatus();
    }

    async function deleteTrashItemForever(trashId) {
      try {
        const res = await fetch(`/api/trash/${encodeURIComponent(trashId)}`, { method: 'DELETE' });
        if (!res.ok) showToast('Could not permanently delete item.', 'error');
      } catch (err) {
        showToast('Delete failed: ' + err, 'error');
      }
      await loadTrashItems();
      pollStatus();
    }

    async function emptyAllTrash() {
      try {
        const res = await fetch('/api/trash', { method: 'DELETE' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) showToast(data.detail || 'Could not empty trash.', 'error');
        else showToast(data.message || 'Trash emptied.', 'info');
      } catch (err) {
        showToast('Empty trash failed: ' + err, 'error');
      }
      await loadTrashItems();
      pollStatus();
    }

    async function cleanOldRecordings() {
      const btn = document.getElementById('btn-clean-old-rec');
      const note = document.getElementById('trash-storage-note');
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/storage/cleanup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ clean_all_recordings: true })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && note && data.cleanup) {
          note.textContent = `Cleaned ${data.cleanup.deleted_recordings} raw recording(s), freed ${data.cleanup.freed_mb} MB.`;
          showToast(note.textContent, 'success');
        } else if (!res.ok) {
          showToast(data.detail || 'Storage cleanup failed.', 'error');
        }
      } catch (err) {
        showToast('Cleanup error: ' + err, 'error');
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

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        const openDialog = [
          ['modal-review-player', closeReviewModal],
          ['modal-new-creator', closeNewCreatorModal],
          ['modal-gemini-key', closeGeminiModal],
          ['modal-trash', closeTrashModal],
        ].find(([id]) => {
          const m = document.getElementById(id);
          return m && !m.classList.contains('hidden');
        });
        if (openDialog) {
          openDialog[1]();
          return;
        }
        if (document.body.classList.contains('menu-open')) {
          toggleNavigation(false);
        }
      }
      if (e.key === 'Tab') {
        const openModal = ['modal-review-player', 'modal-new-creator', 'modal-gemini-key', 'modal-trash']
          .map(id => document.getElementById(id))
          .find(m => m && !m.classList.contains('hidden'));
        if (openModal) {
          const focusables = [...openModal.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
            .filter(el => el.offsetParent !== null);
          if (focusables.length > 0) {
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (e.shiftKey && document.activeElement === first) {
              e.preventDefault();
              last.focus();
            } else if (!e.shiftKey && document.activeElement === last) {
              e.preventDefault();
              first.focus();
            }
          }
        }
      }
      if (e.code === 'Space') {
        const tag = (document.activeElement?.tagName || '').toLowerCase();
        if (tag === 'button' || tag === 'input' || tag === 'textarea' || tag === 'select') return;
        const review = document.getElementById('modal-review-player');
        const vid = document.getElementById('modal-video-player');
        if (review && !review.classList.contains('hidden') && vid) {
          e.preventDefault();
          toggleModalPlay();
        }
      }
    });

    // Startup
    window.addEventListener('DOMContentLoaded', () => {
      initChart();
      loadAISettings();
      pollStatus();
      if (!statusPollHandle) {
        statusPollHandle = setInterval(() => { if (!polling) pollStatus(); }, 1500);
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
  if (document.body.classList.contains('menu-open') && e.target.closest('[onclick]')) {
    const opener = e.target.closest('[onclick]').getAttribute('onclick') || '';
    const opensModal = opener.includes('Modal');
    document.body.classList.remove('menu-open');
    menuButton.setAttribute('aria-expanded', 'false');
    document.querySelector('main').inert = false;
    if (!opensModal && navigation.contains(document.activeElement)) menuButton.focus();
  }
}, true);
matchMedia('(max-width: 960px)').addEventListener('change', () => {
  if (document.body.classList.contains('menu-open')) toggleNavigation(false);
});
