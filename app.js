(function () {
  "use strict";

  let draws = [];
  let boards = [];
  let availableDates = [];
  let customerRateProfiles = {};
  let stateLoaded = false;
  let saveTimer;
  let resultsRefreshInFlight = false;
  const historyDrawCache = new Map();
  let historyLoadDate = "";

  const RATE_TYPES = ["2", "bao2", "3", "xiu3", "4", "head", "tail", "headtail", "da", "straight", "xien3", "xien4"];

  function localDateISO() {
    const date = new Date();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${date.getFullYear()}-${month}-${day}`;
  }

  function parseNumber(value) {
    const digits = String(value ?? "").replace(/\D/g, "");
    return digits ? Number(digits) : 0;
  }

  function formatCurrency(value) {
    const sign = value < 0 ? "-" : "";
    return `${sign}${Math.abs(Math.round(value)).toLocaleString("vi-VN")} ₫`;
  }

  function customerRateProfileKey(name) {
    return String(name || "").trim().replace(/\s+/g, " ").toLowerCase();
  }

  function normalizeCustomerRates(rates = {}) {
    return Object.fromEntries(RATE_TYPES.map((type) => [
      type,
      {
        co: String(rates?.[type]?.co ?? "").trim() || "1",
        win: String(rates?.[type]?.win ?? "").trim() || "1"
      }
    ]));
  }

  function readCustomerRates(customer) {
    return Object.fromEntries(RATE_TYPES.map((type) => [
      type,
      Object.fromEntries([...customer.querySelectorAll(`.customer-rate-input[data-rate-type="${type}"]`)].map((input) => [
        input.dataset.rateKind,
        input.value
      ]))
    ]));
  }

  function saveCustomerRateProfile(customer) {
    const key = customerRateProfileKey(customer.querySelector(".customer-name").value);
    if (key) customerRateProfiles[key] = normalizeCustomerRates(readCustomerRates(customer));
  }

  function applyCustomerRateProfile(customer, rates) {
    const normalizedRates = normalizeCustomerRates(rates);
    customer.querySelectorAll(".customer-rate-input").forEach((input) => {
      input.value = normalizedRates[input.dataset.rateType][input.dataset.rateKind];
    });
  }

  function showToast(message) {
    const toast = document.getElementById("toast");
    toast.textContent = message;
    toast.classList.add("show");
    window.clearTimeout(showToast.timer);
    showToast.timer = window.setTimeout(() => toast.classList.remove("show"), 2600);
  }

  async function requestJSON(url, options) {
    const response = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Yêu cầu thất bại (${response.status})`);
    return data;
  }

  function currentState() {
    return {
      rateProfiles: { ...customerRateProfiles },
      customers: [...document.querySelectorAll(".customer-card")].map((customer) => ({
        name: customer.querySelector(".customer-name").value,
        rates: Object.fromEntries(RATE_TYPES.map((type) => [
          type,
          Object.fromEntries([...customer.querySelectorAll(`.customer-rate-input[data-rate-type="${type}"]`)].map((input) => [
            input.dataset.rateKind,
            input.value
          ]))
        ])),
        message: customer.querySelector(".customer-message").value,
        bets: [...customer.querySelectorAll(".bet-row")].map((row) => ({
          type: row.querySelector(".bet-type").value,
          board: row.querySelector(".bet-board").value,
          number: row.querySelector(".bet-number").value,
          stake: row.querySelector(".bet-stake").value,
          enteredDate: row.dataset.enteredDate || localDateISO()
        }))
      })),
      onlySpecial: document.getElementById("onlySpecial").checked,
      dark: document.body.classList.contains("dark")
    };
  }

  function scheduleSave() {
    if (!stateLoaded) return;
    window.clearTimeout(saveTimer);
    saveTimer = window.setTimeout(async () => {
      try {
        await requestJSON("/api/state", {
          method: "POST",
          body: JSON.stringify(currentState())
        });
      } catch (error) {
        setStatus(`Không lưu được vào database: ${error.message}`, false);
      }
    }, 350);
  }

  function setStatus(message, connected) {
    document.getElementById("syncStatus").textContent = message;
    document.getElementById("statusDot").classList.toggle("offline", !connected);
  }

  function renderBoardOptions() {
    document.querySelectorAll(".bet-board").forEach((select) => {
      const selected = select.value || "all";
      select.replaceChildren(new Option("Tất cả đài", "all"));
      boards.forEach((board) => select.add(new Option(board.label, board.id)));
      if (selected !== "all" && !boards.some((board) => board.id === selected)) {
        select.add(new Option("Đài đã lưu (chưa có kết quả)", selected));
      }
      select.value = selected;
    });
  }

  function addBet(customer, values = {}) {
    const fragment = document.getElementById("betTemplate").content.cloneNode(true);
    const row = fragment.querySelector(".bet-row");
    const board = row.querySelector(".bet-board");

    row.dataset.enteredDate = values.enteredDate || localDateISO();
    const typeSelect = row.querySelector(".bet-type");
    const betType = String(values.type || "bao2");
    if (betType === "2") {
      typeSelect.add(new Option("Đề 2 số (vé cũ)", "2"));
      typeSelect.value = betType;
      typeSelect.disabled = true;
    } else {
      typeSelect.value = betType;
    }
    board.add(new Option("Tất cả đài", "all"));
    boards.forEach((item) => board.add(new Option(item.label, item.id)));
    board.value = values.board || "all";
    row.querySelector(".bet-number").value = values.number || "";
    row.querySelector(".bet-stake").value = values.stake
      ? parseNumber(values.stake).toLocaleString("vi-VN")
      : "";

    row.querySelector(".remove-button").addEventListener("click", () => {
      row.remove();
      calculate();
      scheduleSave();
    });
    row.querySelectorAll("input, select").forEach((control) => {
      control.addEventListener("input", () => {
        row.dataset.enteredDate = localDateISO();
        calculate();
        scheduleSave();
      });
      control.addEventListener("change", () => {
        row.dataset.enteredDate = localDateISO();
        calculate();
        scheduleSave();
      });
    });
    row.querySelector(".bet-stake").addEventListener("blur", (event) => {
      const amount = parseNumber(event.target.value);
      event.target.value = amount ? amount.toLocaleString("vi-VN") : "";
    });
    customer.querySelector(".bet-rows").appendChild(fragment);
  }

  function addCustomer(values = {}) {
    const fragment = document.getElementById("customerTemplate").content.cloneNode(true);
    const customer = fragment.querySelector(".customer-card");
    const customerName = customer.querySelector(".customer-name");
    customerName.value = values.name || "";
    const profileKey = customerRateProfileKey(customerName.value);
    customer.dataset.rateProfileKey = profileKey;
    const savedRates = normalizeCustomerRates(customerRateProfiles[profileKey] || values.rates);
    customer.querySelectorAll(".customer-rate-input").forEach((input) => {
      input.value = savedRates[input.dataset.rateType][input.dataset.rateKind];
      input.addEventListener("input", () => {
        saveCustomerRateProfile(customer);
        calculate();
        scheduleSave();
      });
    });
    customer.querySelector(".customer-message").value = values.message || "";
    customerName.addEventListener("input", () => {
      const key = customerRateProfileKey(customerName.value);
      if (key && key !== customer.dataset.rateProfileKey && customerRateProfiles[key]) {
        applyCustomerRateProfile(customer, customerRateProfiles[key]);
        customer.dataset.rateProfileKey = key;
      }
      calculate();
      scheduleSave();
    });
    customerName.addEventListener("change", () => {
      const key = customerRateProfileKey(customerName.value);
      if (key) {
        if (customerRateProfiles[key]) applyCustomerRateProfile(customer, customerRateProfiles[key]);
        else saveCustomerRateProfile(customer);
        customer.dataset.rateProfileKey = key;
      }
      calculate();
      scheduleSave();
    });
    customer.querySelector(".customer-message").addEventListener("input", scheduleSave);
    customer.querySelector(".add-customer-bet").addEventListener("click", () => {
      addBet(customer);
      calculate();
      scheduleSave();
    });
    customer.querySelector(".parse-message").addEventListener("click", () => parseMessage(customer));
    customer.querySelector(".remove-customer").addEventListener("click", () => {
      customer.remove();
      if (!document.querySelector(".customer-card")) addCustomer();
      calculate();
      scheduleSave();
    });

    document.getElementById("customersList").appendChild(fragment);
    const savedBets = Array.isArray(values.bets) ? values.bets : [];
    if (savedBets.length) savedBets.forEach((bet) => addBet(customer, bet));
    else addBet(customer);
    return customer;
  }

  async function parseMessage(customer) {
    const textarea = customer.querySelector(".customer-message");
    const button = customer.querySelector(".parse-message");
    const status = customer.querySelector(".parse-status");
    button.disabled = true;
    status.textContent = "Đang nhận diện cược…";
    try {
      const result = await requestJSON("/api/parse-message", {
        method: "POST",
        body: JSON.stringify({ message: textarea.value })
      });
      result.bets.forEach((bet) => addBet(customer, bet));
      textarea.value = "";
      calculate();
      scheduleSave();
      status.textContent = `Đã nhận ${result.bets.length} dòng cược và dò kết quả.`;
    } catch (error) {
      status.textContent = error.message;
      showToast(error.message);
    } finally {
      button.disabled = false;
    }
  }

  function renderResults(preferLatest = false) {
    const dateSelect = document.getElementById("resultDate");
    const previousDate = dateSelect.value;
    dateSelect.replaceChildren();
    if (!availableDates.length) {
      dateSelect.add(new Option("Chưa có dữ liệu", ""));
      dateSelect.disabled = true;
    } else {
      dateSelect.disabled = false;
      availableDates.forEach((date) => dateSelect.add(new Option(date, date)));
      dateSelect.value = !preferLatest && availableDates.includes(previousDate)
        ? previousDate
        : availableDates[0];
    }

    const selectedDate = dateSelect.value;
    const selectedRegion = document.getElementById("regionFilter").value;
    const visibleDraws = draws.filter((draw) =>
      draw.date === selectedDate && (selectedRegion === "all" || draw.region === selectedRegion)
    );
    const list = document.getElementById("resultsList");
    list.replaceChildren();

    if (!visibleDraws.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = "Chưa có kết quả cho ngày/khu vực đã chọn. Hãy thử cập nhật lại sau giờ quay.";
      list.appendChild(empty);
      calculate();
      return;
    }

    visibleDraws.forEach((draw) => {
      const card = document.createElement("article");
      card.className = "draw-card";
      const header = document.createElement("div");
      header.className = "draw-card-header";
      const title = document.createElement("h3");
      title.textContent = `${draw.regionLabel} · ${draw.province}`;
      const date = document.createElement("span");
      date.textContent = draw.date;
      header.append(title, date);
      card.appendChild(header);

      const numbers = document.createElement("div");
      numbers.className = "prize-lines";
      const orderedNumbers = [...draw.numbers].sort((a, b) => {
        if (a.prize === "DB") return 1;
        if (b.prize === "DB") return -1;
        return Number(a.prize.slice(1)) - Number(b.prize.slice(1));
      });
      orderedNumbers.forEach((item) => {
        const line = document.createElement("div");
        line.className = item.prize === "DB" ? "prize-line special" : "prize-line";
        const label = document.createElement("span");
        label.textContent = item.prize;
        const values = document.createElement("strong");
        values.textContent = item.number;
        line.append(label, values);
        numbers.appendChild(line);
      });
      card.appendChild(numbers);
      list.appendChild(card);
    });
    calculate();
  }

  async function loadResults() {
    const previousLatestDate = availableDates[0];
    const wasShowingLatest = previousLatestDate
      && document.getElementById("resultDate").value === previousLatestDate;
    const data = await requestJSON("/api/results");
    draws = data.draws;
    boards = data.boards;
    availableDates = data.availableDates;
    const preferLatest = wasShowingLatest
      && availableDates[0]
      && availableDates[0] !== previousLatestDate;
    renderBoardOptions();
    renderResults(preferLatest);

    if (data.lastSyncAt) {
      const updated = new Date(data.lastSyncAt).toLocaleString("vi-VN");
      const latestDate = data.availableDates[0] ? ` · Kỳ mới nhất: ${data.availableDates[0]}` : "";
      const error = data.lastSyncError ? ` · Lỗi cập nhật: ${data.lastSyncError}` : "";
      setStatus(`Lưu trong database · Cập nhật lần cuối ${updated}${latestDate}${error}`, !data.lastSyncError);
    } else if (data.lastSyncError) {
      setStatus(`Chưa đồng bộ được: ${data.lastSyncError}`, false);
    } else {
      setStatus("Database chưa có kết quả; đang chờ đồng bộ.", true);
    }
  }

  function normalizeRateProfiles(customers, savedProfiles) {
    const profiles = {};
    if (savedProfiles && typeof savedProfiles === "object" && !Array.isArray(savedProfiles)) {
      Object.entries(savedProfiles).forEach(([name, rates]) => {
        const key = customerRateProfileKey(name);
        if (key && rates && typeof rates === "object" && !Array.isArray(rates)) {
          profiles[key] = normalizeCustomerRates(rates);
        }
      });
    }
    customers.forEach((customer) => {
      const key = customerRateProfileKey(customer.name);
      if (key && !profiles[key]) profiles[key] = normalizeCustomerRates(customer.rates);
    });
    return profiles;
  }

  function normalizeState(state) {
    const oldRates = state.rates || { 2: 70, 3: 400, 4: 800 };
    const migrateRates = (multiplier, perTypeRates = {}, payoutAmounts = false) => {
      const commonRate = String(multiplier ?? "").trim();
      const rates = {};
      RATE_TYPES.forEach((type) => {
        const oldRate = commonRate || String(perTypeRates[type] ?? "").trim();
        const amount = Number(oldRate);
        const win = oldRate && Number.isFinite(amount)
          ? String(payoutAmounts ? amount / 1000 : amount)
          : "1";
        rates[type] = { co: "1", win };
      });
      return rates;
    };
    if (Array.isArray(state.customers)) {
      const customers = state.customers.map((customer) => {
        const bets = Array.isArray(customer.bets) ? customer.bets : [];
        const oldMultiplier = bets.find((bet) => bet.multiplier)?.multiplier;
        const hasNestedRates = customer.rates && Object.values(customer.rates).some(
          (rate) => rate && typeof rate === "object"
        );
        return {
          ...customer,
          rates: hasNestedRates
            ? customer.rates
            : customer.rates && typeof customer.rates === "object"
              ? migrateRates("", customer.rates, true)
              : migrateRates(customer.multiplier ?? oldMultiplier),
          message: customer.message || "",
          bets: bets.map(({ multiplier, ...bet }) => bet)
        };
      });
      return {
        ...state,
        customers,
        rateProfiles: normalizeRateProfiles(customers, state.rateProfiles)
      };
    }
    const bets = Array.isArray(state.bets) ? state.bets : [];
    const oldMultiplier = bets.find((bet) => bet.multiplier)?.multiplier;
    const rates = migrateRates(oldMultiplier, oldRates);
    const customers = [{
      name: "",
      rates,
      message: "",
      bets: bets.map(({ multiplier, ...bet }) => bet)
    }];
    return {
      customers,
      rateProfiles: normalizeRateProfiles(customers, state.rateProfiles),
      onlySpecial: state.onlySpecial === true,
      dark: state.dark === true
    };
  }

  function betNumbers(betType, value) {
    if (["da", "straight", "xien3", "xien4"].includes(betType)) {
      return value.split(".").map((number) => number.trim()).filter(Boolean);
    }
    const length = betType === "bao2" || betType === "2" || betType === "headtail"
      ? 2
      : betType === "xiu3"
        ? 3
        : betType === "head" || betType === "tail"
          ? 1
          : Number(betType);
    const digits = value.replace(/\D/g, "").slice(-length);
    return digits ? [digits.padStart(length, "0")] : [];
  }

  function countHitsByBoard(drawsForDate, number, board, specialOnly) {
    const hits = new Map();
    drawsForDate.forEach((draw) => {
      if (board !== "all" && board !== draw.boardId) return;
      const count = draw.numbers.filter((item) =>
        (!specialOnly || item.prize === "DB") && item.number.endsWith(number)
      ).length;
      if (count) hits.set(draw.boardId, (hits.get(draw.boardId) || 0) + count);
    });
    return hits;
  }

  function countBetMatches(drawsForDate, betType, numbers, board, specialOnly) {
    const isCombination = ["da", "straight", "xien3", "xien4"].includes(betType);
    if (!isCombination) {
      const number = numbers[0];
      return drawsForDate.reduce((count, draw) => {
        if (board !== "all" && board !== draw.boardId) return count;
        return count + draw.numbers.filter((item) => {
          if (specialOnly && item.prize !== "DB") return false;
          if (betType === "headtail") {
            const edgePrize = draw.region === "north" ? "G7" : "G8";
            return (item.prize === "DB" || item.prize === edgePrize) && item.number.endsWith(number);
          }
          if (betType === "xiu3") {
            return (item.prize === "DB" || item.prize === "G7") && item.number.endsWith(number);
          }
          if (betType === "head") return item.number.slice(-2, -1) === number;
          if (betType === "tail") return item.number.slice(-1) === number;
          return item.number.endsWith(number);
        }).length;
      }, 0);
    }

    const hitsByNumber = numbers.map((number) => countHitsByBoard(drawsForDate, number, board, specialOnly));
    const boardIds = new Set(hitsByNumber.flatMap((hits) => [...hits.keys()]));
    if (betType === "da") {
      let total = 0;
      for (let first = 0; first < hitsByNumber.length; first += 1) {
        for (let second = first + 1; second < hitsByNumber.length; second += 1) {
          boardIds.forEach((boardId) => {
            total += (hitsByNumber[first].get(boardId) || 0) * (hitsByNumber[second].get(boardId) || 0);
          });
        }
      }
      return total;
    }
    if (betType === "straight" || board !== "all") {
      return [...boardIds].reduce((total, boardId) => {
        const combinations = hitsByNumber.reduce((product, hits) => product * (hits.get(boardId) || 0), 1);
        return total + combinations;
      }, 0);
    }

    const totalCombinations = hitsByNumber.reduce((product, hits) =>
      product * [...hits.values()].reduce((sum, count) => sum + count, 0), 1);
    const sameBoardCombinations = [...boardIds].reduce((total, boardId) =>
      total + hitsByNumber.reduce((product, hits) => product * (hits.get(boardId) || 0), 1), 0);
    return Math.max(0, totalCombinations - sameBoardCombinations);
  }

  function betWinningAmount(enteredStake, winRate, matchCount) {
    return enteredStake * winRate * matchCount;
  }

  function betStakeAmount(betType, board, stake, drawsForDate, numberCount = 0) {
    if (betType === "headtail") return stake * 2;
    if (betType === "xiu3") return stake * (board === "all" ? drawsForDate.length || 1 : 1);
    if (betType === "da") {
      const combinations = numberCount * (numberCount - 1) / 2;
      if (board !== "all") {
        const region = board.split("|", 1)[0];
        return stake * combinations * (region === "central" || region === "south" ? 36 : 1);
      }
      const regionalDraws = drawsForDate.filter((draw) => draw.region === "central" || draw.region === "south");
      const northDraws = drawsForDate.filter((draw) => draw.region === "north");
      const drawMultiplier = regionalDraws.length * 36 + northDraws.length;
      return stake * combinations * (drawMultiplier || 36);
    }
    const multiplier = betType === "bao2" ? 18 : betType === "3" ? 17 : 1;
    if (multiplier === 1) return stake;
    if (board !== "all") {
      const region = board.split("|", 1)[0];
      return region === "central" || region === "south" ? stake * multiplier : stake;
    }

    const draws = drawsForDate.filter((draw) =>
      draw.region === "central" || draw.region === "south"
    );
    const northDraws = drawsForDate.filter((draw) => draw.region === "north");
    const drawMultiplier = draws.length * multiplier + northDraws.length;
    return stake * (drawMultiplier || multiplier);
  }

  function calculate() {
    const selectedDate = document.getElementById("resultDate").value;
    const selectedDraws = draws.filter((draw) => draw.date === selectedDate);
    const onlySpecial = document.getElementById("onlySpecial").checked;
    const today = localDateISO();
    let totalStake = 0;
    let totalCo = 0;
    let totalWinning = 0;
    let todayStake = 0;
    let todayCo = 0;
    let todayWinning = 0;
    let todayMissingRate = false;
    let customerIndex = 0;
    const dailyCustomers = [];

    document.querySelectorAll(".customer-card").forEach((customer) => {
      customerIndex += 1;
      let customerStake = 0;
      let customerCo = 0;
      let customerWinning = 0;
      let customerTodayStake = 0;
      let customerTodayCo = 0;
      let customerTodayWinning = 0;
      let completeBets = 0;
      let missingRate = false;
      const rates = Object.fromEntries(RATE_TYPES.map((type) => [
        type,
        Object.fromEntries([...customer.querySelectorAll(`.customer-rate-input[data-rate-type="${type}"]`)].map((input) => [
          input.dataset.rateKind,
          input.value.trim()
        ]))
      ]));

      customer.querySelectorAll(".bet-row").forEach((row) => {
        const betType = row.querySelector(".bet-type").value;
        const numbers = betNumbers(betType, row.querySelector(".bet-number").value);
        const board = row.querySelector(".bet-board").value;
        const enteredStake = parseNumber(row.querySelector(".bet-stake").value);
        const stake = betStakeAmount(betType, board, enteredStake, selectedDraws, numbers.length);
        const rate = rates[betType] || {};
        const coValue = rate.co || "";
        const winValue = rate.win || "";
        const coRate = Number(coValue);
        const winRate = Number(winValue);
        const enteredToday = (row.dataset.enteredDate || today) === today;
        customerStake += stake;
        if (enteredToday) customerTodayStake += stake;

        if (!numbers.length || !stake) return;
        completeBets += 1;
        if (!coValue || !winValue) {
          missingRate = true;
          if (enteredToday) todayMissingRate = true;
        }
        if (coValue && Number.isFinite(coRate)) {
          const co = stake * coRate;
          customerCo += co;
          if (enteredToday) customerTodayCo += co;
        }
        if (!selectedDate) return;

        const specialOnly = onlySpecial || betType === "2";
        const matchCount = countBetMatches(selectedDraws, betType, numbers, board, specialOnly);
        const winning = winValue && Number.isFinite(winRate)
          ? betWinningAmount(enteredStake, winRate, matchCount)
          : 0;
        customerWinning += winning;
        if (enteredToday) customerTodayWinning += winning;
      });

      customer.querySelector(".customer-stake").textContent = formatCurrency(customerStake);
      customer.querySelector(".customer-co").textContent = formatCurrency(customerCo);
      customer.querySelector(".customer-winning").textContent = formatCurrency(customerWinning);
      customer.querySelector(".customer-net").textContent = formatCurrency(customerCo - customerWinning);
      const outcome = customer.querySelector(".customer-outcome");
      const outcomeText = !completeBets
        ? "Chưa nhập cược"
        : !selectedDate
          ? "Chờ kết quả"
          : missingRate
            ? "Cài hệ số loại cược"
            : customerWinning > 0
              ? "CÓ TRÚNG"
              : "CHƯA TRÚNG";
      outcome.textContent = outcomeText;
      outcome.classList.toggle("won", outcomeText === "CÓ TRÚNG");
      outcome.classList.toggle("lost", outcomeText === "CHƯA TRÚNG");
      outcome.classList.toggle("pending", !["CÓ TRÚNG", "CHƯA TRÚNG"].includes(outcomeText));
      totalStake += customerStake;
      totalCo += customerCo;
      totalWinning += customerWinning;
      todayStake += customerTodayStake;
      todayCo += customerTodayCo;
      todayWinning += customerTodayWinning;
      if (customerTodayStake > 0) {
        dailyCustomers.push({
          name: customer.querySelector(".customer-name").value.trim() || `Khách hàng ${customerIndex}`,
          stake: customerTodayStake,
          co: customerTodayCo,
          winning: customerTodayWinning
        });
      }
    });

    document.getElementById("totalStake").textContent = formatCurrency(totalStake);
    document.getElementById("totalCo").textContent = formatCurrency(totalCo);
    document.getElementById("totalWinning").textContent = formatCurrency(totalWinning);
    document.getElementById("netAmount").textContent = formatCurrency(totalCo - totalWinning);
    document.getElementById("todayDate").textContent = new Date().toLocaleDateString("vi-VN", {
      weekday: "long",
      year: "numeric",
      month: "long",
      day: "numeric"
    });
    document.getElementById("todayDrawContext").textContent =
      selectedDate ? `Kỳ đối chiếu: ${selectedDate}` : "Chưa có kỳ kết quả để đối chiếu";
    document.getElementById("todayStake").textContent = formatCurrency(todayStake);
    document.getElementById("todayCo").textContent = formatCurrency(todayCo);
    document.getElementById("todayWinning").textContent = formatCurrency(todayWinning);
    document.getElementById("todayNet").textContent = formatCurrency(todayCo - todayWinning);
    document.getElementById("todayRateWarning").hidden = !todayMissingRate;
    renderTodayCustomers(dailyCustomers);
    updateHistoryDates();
  }

  function updateHistoryDates() {
    const select = document.getElementById("historyDate");
    const selected = select.value;
    const dates = [...new Set([...document.querySelectorAll(".bet-row")]
      .filter((row) => row.querySelector(".bet-number").value.trim()
        && parseNumber(row.querySelector(".bet-stake").value))
      .map((row) => row.dataset.enteredDate || localDateISO()))]
      .sort((left, right) => right.localeCompare(left));
    select.replaceChildren();
    dates.forEach((date) => select.add(new Option(date, date)));
    select.disabled = dates.length === 0;
    if (!dates.length) {
      select.add(new Option("Chưa có dữ liệu cược", ""));
      historyLoadDate = "";
      renderHistoryTotals([], false, false);
      return;
    }
    select.value = dates.includes(selected) ? selected : dates[0];
    if (historyDrawCache.has(select.value)) {
      renderHistoryTotals(historyDrawCache.get(select.value), true, true);
    } else if (historyLoadDate !== select.value) {
      loadHistoryDate(select.value);
    }
  }

  async function loadHistoryDate(date) {
    if (!date || historyLoadDate === date) return;
    historyLoadDate = date;
    const status = document.getElementById("historyResultStatus");
    status.textContent = `Đang tải kết quả ngày ${date}…`;
    try {
      if (!historyDrawCache.has(date)) {
        const data = await requestJSON(`/api/results?date=${encodeURIComponent(date)}`);
        historyDrawCache.set(date, data.draws);
      }
      if (document.getElementById("historyDate").value === date) {
        renderHistoryTotals(historyDrawCache.get(date), true, true);
      }
    } catch (error) {
      if (document.getElementById("historyDate").value === date) {
        historyLoadDate = "";
        status.textContent = `Không tải được lịch sử kết quả: ${error.message}`;
      }
    }
  }

  function renderHistoryTotals(historyDraws, hasResults, resultsLoaded) {
    const body = document.getElementById("historyCustomers");
    body.replaceChildren();
    const date = document.getElementById("historyDate").value;
    const customers = [];
    let totalStake = 0;
    let totalCo = 0;
    let totalWinning = 0;
    let missingRate = false;

    document.querySelectorAll(".customer-card").forEach((customer, index) => {
      const totals = { name: customer.querySelector(".customer-name").value.trim() || `Khách hàng ${index + 1}`, stake: 0, co: 0, winning: 0 };
      const rates = Object.fromEntries(RATE_TYPES.map((type) => [
        type,
        Object.fromEntries([...customer.querySelectorAll(`.customer-rate-input[data-rate-type="${type}"]`)].map((input) => [
          input.dataset.rateKind,
          input.value.trim()
        ]))
      ]));
      customer.querySelectorAll(".bet-row").forEach((row) => {
        if ((row.dataset.enteredDate || localDateISO()) !== date) return;
        const betType = row.querySelector(".bet-type").value;
        const numbers = betNumbers(betType, row.querySelector(".bet-number").value);
        const enteredStake = parseNumber(row.querySelector(".bet-stake").value);
        const board = row.querySelector(".bet-board").value;
        const stake = betStakeAmount(betType, board, enteredStake, historyDraws, numbers.length);
        if (!numbers.length || !stake) return;
        const rate = rates[betType] || {};
        totals.stake += stake;
        if (rate.co && Number.isFinite(Number(rate.co))) totals.co += stake * Number(rate.co);
        else missingRate = true;
        if (rate.win && Number.isFinite(Number(rate.win))) {
          if (hasResults) {
            const matches = countBetMatches(
              historyDraws,
              betType,
              numbers,
              board,
              document.getElementById("onlySpecial").checked || betType === "2"
            );
            totals.winning += betWinningAmount(enteredStake, Number(rate.win), matches);
          }
        } else {
          missingRate = true;
        }
      });
      if (totals.stake) customers.push(totals);
      totalStake += totals.stake;
      totalCo += totals.co;
      totalWinning += totals.winning;
    });

    document.getElementById("historyStake").textContent = formatCurrency(totalStake);
    document.getElementById("historyCo").textContent = formatCurrency(totalCo);
    document.getElementById("historyWinning").textContent = formatCurrency(totalWinning);
    document.getElementById("historyNet").textContent = formatCurrency(totalCo - totalWinning);
    document.getElementById("historyRateWarning").hidden = !missingRate;
    const status = document.getElementById("historyResultStatus");
    if (resultsLoaded && !hasResults) {
      status.textContent = `Chưa có kết quả xổ số được lưu cho ngày ${date}; tiền trúng chưa thể đối chiếu.`;
    } else if (hasResults) {
      status.textContent = `Đã đối chiếu ${historyDraws.length} đài theo kết quả ngày ${date}.`;
    }
    if (!customers.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 5;
      cell.className = "table-empty";
      cell.textContent = "Ngày này chưa có cược.";
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    customers.forEach((customer) => {
      const row = document.createElement("tr");
      const name = document.createElement("th");
      name.scope = "row";
      name.textContent = customer.name;
      row.appendChild(name);
      [customer.stake, customer.co, customer.winning, customer.co - customer.winning].forEach((amount) => {
        const cell = document.createElement("td");
        cell.textContent = formatCurrency(amount);
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }

  function renderTodayCustomers(customers) {
    const body = document.getElementById("todayCustomers");
    body.replaceChildren();
    if (!customers.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 5;
      cell.className = "table-empty";
      cell.textContent = "Chưa có cược nào được nhập hôm nay.";
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }

    customers.forEach((customer) => {
      const row = document.createElement("tr");
      const name = document.createElement("th");
      name.scope = "row";
      name.textContent = customer.name;
      row.appendChild(name);
      [customer.stake, customer.co, customer.winning, customer.co - customer.winning].forEach((amount) => {
        const cell = document.createElement("td");
        cell.textContent = formatCurrency(amount);
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }

  async function loadAdminUsers() {
    const data = await requestJSON("/api/users");
    adminUsers = data.users;
    renderAdminUsers();
  }

  function renderAdminUsers() {
    const body = document.getElementById("adminUsersList");
    const staffSelect = document.getElementById("resetStaffUser");
    body.replaceChildren();
    staffSelect.replaceChildren();
    const staff = adminUsers.filter((user) => user.role === "staff");
    staff.forEach((user) => staffSelect.add(new Option(user.username, String(user.id))));
    document.getElementById("resetStaffPasswordForm").hidden = !staff.length;
    if (!adminUsers.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 4;
      cell.className = "table-empty";
      cell.textContent = "Chưa có tài khoản.";
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }

    adminUsers.forEach((user) => {
      const row = document.createElement("tr");
      const username = document.createElement("th");
      username.scope = "row";
      username.textContent = user.username;
      const role = document.createElement("td");
      role.textContent = user.role === "admin" ? "Admin" : "Nhân viên";
      const status = document.createElement("td");
      status.textContent = user.isActive ? "Đang hoạt động" : "Đã khóa";
      const actions = document.createElement("td");
      if (user.role === "staff") {
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "secondary-button account-action";
        toggle.textContent = user.isActive ? "Khóa" : "Mở khóa";
        toggle.addEventListener("click", async () => {
          try {
            await requestJSON(`/api/users/${user.id}`, {
              method: "POST",
              body: JSON.stringify({ action: "set-active", active: !user.isActive })
            });
            await loadAdminUsers();
          } catch (error) {
            showToast(`Không cập nhật được tài khoản: ${error.message}`);
          }
        });
        actions.appendChild(toggle);
      }
      row.append(username, role, status, actions);
      body.appendChild(row);
    });
  }

  async function restoreState() {
    const stored = await requestJSON("/api/state");
    let state = normalizeState(stored.state);
    const previous = window.localStorage.getItem("lotteryCalculatorState");
    if (!stored.saved && previous) {
      try {
        state = normalizeState(JSON.parse(previous));
      } catch (error) {
        showToast(`Không đọc được dữ liệu cũ: ${error.message}`);
      }
    }
    customerRateProfiles = state.rateProfiles || {};
    if (!state.customers.some((customer) => customer.bets?.length)) {
      state.customers = [{ name: "", rates: {}, message: "", bets: [] }];
    }

    document.getElementById("onlySpecial").checked = state.onlySpecial === true;
    if (state.dark) document.body.classList.add("dark");
    state.customers.forEach(addCustomer);
    document.getElementById("themeIcon").textContent = state.dark ? "☀" : "☾";
    stateLoaded = true;

    if (!stored.saved || stored.state.version !== 7 || !stored.state.rateProfiles) {
      await requestJSON("/api/state", {
        method: "POST",
        body: JSON.stringify(currentState())
      });
      window.localStorage.removeItem("lotteryCalculatorState");
    }
  }

  async function syncResults() {
    const button = document.getElementById("syncResults");
    button.disabled = true;
    button.textContent = "Đang cập nhật…";
    setStatus("Đang lấy kết quả từ nguồn tham khảo…", true);
    try {
      const result = await requestJSON("/api/sync", { method: "POST", body: "{}" });
      await loadResults();
      showToast(`Đã lưu ${result.drawCount} đài vào database`);
    } catch (error) {
      setStatus(`Cập nhật thất bại: ${error.message}`, false);
      showToast("Không cập nhật được kết quả. Dữ liệu cũ vẫn được giữ.");
    } finally {
      button.disabled = false;
      button.textContent = "↻ Cập nhật";
    }
  }

  async function refreshResultsIfVisible() {
    if (document.visibilityState !== "visible" || resultsRefreshInFlight) return;
    resultsRefreshInFlight = true;
    try {
      await loadResults();
    } catch (error) {
      setStatus(`Không tự làm mới được kết quả: ${error.message}`, false);
    } finally {
      resultsRefreshInFlight = false;
    }
  }

  let authMode = "";
  let installPrompt;
  let appStarted = false;
  let currentUser = null;
  let adminUsers = [];

  function showAuthGate(mode, remote) {
    authMode = mode;
    const setup = mode === "setup";
    document.getElementById("appShell").hidden = true;
    document.getElementById("authGate").hidden = false;
    document.getElementById("authTitle").textContent = setup
      ? remote ? "Thiết lập trên máy tính" : "Tạo mật khẩu truy cập"
      : "Đăng nhập";
    document.getElementById("authDescription").textContent = setup
      ? remote
        ? "Hãy mở ứng dụng trên máy tính đang chạy để tạo tài khoản Admin trước khi kết nối điện thoại."
        : "Tạo tài khoản Admin đầu tiên. Tài khoản này có toàn quyền quản lý sổ và người dùng."
      : "Nhập tài khoản để truy cập dữ liệu trên máy tính.";
    document.getElementById("authUsernameLabel").hidden = setup && remote;
    document.getElementById("authUsername").value = setup ? "admin" : "";
    document.getElementById("authUsername").readOnly = setup;
    document.getElementById("authUsername").autocomplete = setup ? "username" : "username";
    document.getElementById("authPasswordLabel").hidden = setup && remote;
    document.getElementById("authConfirmLabel").hidden = !setup || remote;
    document.getElementById("authConfirm").required = setup && !remote;
    document.getElementById("authPassword").autocomplete = setup ? "new-password" : "current-password";
    document.getElementById("authUsername").required = !remote || !setup;
    document.getElementById("authSubmit").hidden = setup && remote;
    document.getElementById("authSubmit").textContent = setup ? "Lưu mật khẩu" : "Đăng nhập";
    document.getElementById("authError").hidden = true;
  }

  async function startApplication(user) {
    if (appStarted) return;
    appStarted = true;
    currentUser = user;
    document.getElementById("authGate").hidden = true;
    document.getElementById("appShell").hidden = false;
    document.getElementById("logoutButton").hidden = false;
    document.getElementById("adminUsersPanel").hidden = user?.role !== "admin";
    document.getElementById("installApp").hidden = !installPrompt && !/iphone|ipad|ipod/i.test(navigator.userAgent);
    try {
      await loadResults();
      await restoreState();
      renderBoardOptions();
      renderResults();
      calculate();
      if (user?.role === "admin") await loadAdminUsers();
    } catch (error) {
      appStarted = false;
      setStatus(`Không kết nối được backend/database: ${error.message}`, false);
      document.getElementById("resultsList").innerHTML =
        '<p class="empty-state">Hãy chạy ứng dụng bằng lệnh <code>python app.py</code>.</p>';
      showToast("Không tải được dữ liệu từ database");
    }
  }

  async function initializeAccess() {
    try {
      const auth = await requestJSON("/api/auth/status");
      if (auth.setupRequired) showAuthGate("setup", auth.remote);
      else if (auth.requiresLogin) showAuthGate("login", auth.remote);
      else await startApplication(auth.user);
    } catch (error) {
      showAuthGate("login", false);
      document.getElementById("authTitle").textContent = "Không kết nối được";
      document.getElementById("authDescription").textContent =
        `Không kết nối được máy tính: ${error.message}`;
      document.getElementById("authSubmit").hidden = true;
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    if ("serviceWorker" in navigator && window.isSecureContext) {
      navigator.serviceWorker.register("/sw.js").catch((error) => {
        showToast(`Không đăng ký được PWA: ${error.message}`);
      });
    }
    window.addEventListener("beforeinstallprompt", (event) => {
      event.preventDefault();
      installPrompt = event;
      document.getElementById("installApp").hidden = false;
    });
    document.getElementById("installApp").addEventListener("click", async () => {
      if (!installPrompt) {
        showToast("Trên iPhone: mở Chia sẻ rồi chọn Thêm vào màn hình chính.");
        return;
      }
      installPrompt.prompt();
      await installPrompt.userChoice;
      installPrompt = null;
      document.getElementById("installApp").hidden = true;
    });
    document.getElementById("authForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const password = document.getElementById("authPassword").value;
      const errorElement = document.getElementById("authError");
      errorElement.hidden = true;
      try {
        if (authMode === "setup") {
          if (password !== document.getElementById("authConfirm").value) {
            throw new Error("Hai mật khẩu chưa khớp.");
          }
          const result = await requestJSON("/api/auth/setup", {
            method: "POST",
            body: JSON.stringify({ password })
          });
          document.getElementById("authForm").reset();
          await startApplication(result.user);
        } else {
          const result = await requestJSON("/api/auth/login", {
            method: "POST",
            body: JSON.stringify({
              username: document.getElementById("authUsername").value.trim(),
              password
            })
          });
          document.getElementById("authForm").reset();
          await startApplication(result.user);
        }
      } catch (error) {
        errorElement.textContent = error.message;
        errorElement.hidden = false;
      }
    });
    document.getElementById("createStaffForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await requestJSON("/api/users", {
          method: "POST",
          body: JSON.stringify({
            username: document.getElementById("newStaffUsername").value.trim(),
            password: document.getElementById("newStaffPassword").value
          })
        });
        event.currentTarget.reset();
        await loadAdminUsers();
        showToast("Đã tạo tài khoản nhân viên.");
      } catch (error) {
        showToast(`Không tạo được tài khoản: ${error.message}`);
      }
    });
    document.getElementById("resetStaffPasswordForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const userId = document.getElementById("resetStaffUser").value;
      try {
        await requestJSON(`/api/users/${userId}`, {
          method: "POST",
          body: JSON.stringify({
            action: "reset-password",
            password: document.getElementById("staffResetPassword").value
          })
        });
        event.currentTarget.reset();
        await loadAdminUsers();
        showToast("Đã đặt lại mật khẩu và đăng xuất tài khoản nhân viên.");
      } catch (error) {
        showToast(`Không đặt lại được mật khẩu: ${error.message}`);
      }
    });
    document.getElementById("logoutButton").addEventListener("click", async () => {
      try {
        await requestJSON("/api/auth/logout", { method: "POST", body: "{}" });
        appStarted = false;
        currentUser = null;
        showAuthGate("login", !window.location.hostname.match(/^(localhost|127(?:\.\d{1,3}){3})$/));
      } catch (error) {
        showToast(`Không đăng xuất được: ${error.message}`);
      }
    });
    window.setInterval(refreshResultsIfVisible, 5 * 60 * 1000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshResultsIfVisible();
    });

    document.querySelectorAll(".section-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        const selectedView = tab.dataset.view;
        document.querySelectorAll(".view-section").forEach((section) => {
          section.hidden = section.id !== selectedView;
        });
        document.querySelectorAll(".section-tab").forEach((item) => {
          const selected = item === tab;
          item.classList.toggle("active", selected);
          if (selected) item.setAttribute("aria-current", "page");
          else item.removeAttribute("aria-current");
        });
      });
    });
    document.getElementById("addCustomer").addEventListener("click", () => {
      addCustomer();
      calculate();
      scheduleSave();
    });
    document.getElementById("calculate").addEventListener("click", () => {
      calculate();
      showToast("Đã tính lại tiền");
    });
    document.getElementById("syncResults").addEventListener("click", syncResults);
    document.getElementById("resultDate").addEventListener("change", () => {
      renderResults();
      calculate();
    });
    document.getElementById("historyDate").addEventListener("change", (event) => {
      loadHistoryDate(event.target.value);
    });
    document.getElementById("regionFilter").addEventListener("change", renderResults);
    document.getElementById("onlySpecial").addEventListener("change", () => {
      calculate();
      scheduleSave();
    });
    document.getElementById("themeToggle").addEventListener("click", () => {
      document.body.classList.toggle("dark");
      document.getElementById("themeIcon").textContent =
        document.body.classList.contains("dark") ? "☀" : "☾";
      scheduleSave();
    });

    initializeAccess();
  });
})();
