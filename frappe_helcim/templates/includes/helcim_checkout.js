frappe.ready(() => {
	const root = document.getElementById("helcim-checkout");
	if (!root) {
		return;
	}

	const token = root.dataset.token;
	const pay_button = document.getElementById("helcim-pay");
	const save_card = document.getElementById("helcim-save-card");
	const message = document.getElementById("helcim-message");
	const pay_label = pay_button.textContent;

	// Called by path rather than through frappe.call's default of posting to the site root, so a reverse
	// proxy that puts the site behind a login can let exactly these two endpoints through for guests.
	const START_URL = "/api/method/frappe_helcim.checkout.start_checkout";
	const CONFIRM_URL = "/api/method/frappe_helcim.checkout.confirm_payment";

	let checkout_token = null;
	let confirming = false;

	function show_message(text, is_error) {
		message.textContent = text;
		message.className = "mt-3 mb-0 " + (is_error ? "text-danger" : "text-muted");
	}

	// frappe.call has already put the server's own explanation, if it gave one, into the message element
	// (the `error_msg` option). The fallback covers failures that never reached the server's code.
	function show_failure(fallback) {
		if (!message.textContent.trim()) {
			message.textContent = fallback;
		}
		message.className = "mt-3 mb-0 text-danger";
	}

	function set_busy(busy, label) {
		pay_button.disabled = busy;
		pay_button.textContent = busy ? label : pay_label;
		if (save_card) {
			save_card.disabled = busy;
		}
	}

	function close_modal() {
		if (typeof removeHelcimPayIframe === "function") {
			removeHelcimPayIframe();
		}
	}

	// Either the payment is recorded and the customer moves on, or they are told it is safe to leave.
	function handle_result(result) {
		if (result && result.redirect_to) {
			window.location.href = result.redirect_to;
			return true;
		}
		if (result && result.message) {
			set_busy(true, pay_label);
			show_message(result.message, false);
			return true;
		}
		return false;
	}

	function start() {
		show_message("", false);
		set_busy(true, __("Opening secure payment form..."));

		frappe.call({
			url: START_URL,
			type: "POST",
			args: { token: token, save_card: save_card && save_card.checked ? 1 : 0 },
			error_msg: "#helcim-message",
			callback: (r) => {
				if (r.exc) {
					return;
				}
				const result = r.message || {};
				if (handle_result(result)) {
					return;
				}
				if (!result.checkout_token || typeof appendHelcimPayIframe !== "function") {
					set_busy(false);
					show_message(__("The payment form could not be opened. Please try again."), true);
					return;
				}
				checkout_token = result.checkout_token;
				appendHelcimPayIframe(checkout_token);
				// Helcim's script only logs to the console when it will not open the form.
				if (!document.getElementById("helcimPayIframe")) {
					set_busy(false);
					show_message(__("The payment form could not be opened. Please try again."), true);
				}
			},
		}).fail(() => {
			// Covers every failure. frappe.call's own `error` option only runs for validation errors.
			set_busy(false);
			show_failure(__("The payment could not be started. Please try again in a few minutes."));
		});
	}

	function confirm_payment(event_message) {
		confirming = true;
		close_modal();
		set_busy(true, __("Confirming your payment..."));

		frappe.call({
			url: CONFIRM_URL,
			type: "POST",
			args: {
				token: token,
				// Sent exactly as received: the server checks Helcim's hash over this text.
				event_message: typeof event_message === "string" ? event_message : JSON.stringify(event_message),
			},
			error_msg: "#helcim-message",
			callback: (r) => {
				if (!r.exc && !handle_result(r.message)) {
					show_message(__("Your payment was received and is being confirmed. You do not need to pay again."), false);
				}
			},
		}).fail(() => {
			// The card was charged, so the Pay button stays disabled: never invite a second payment from here.
			show_failure(
				__("Your payment was received but could not be confirmed yet. Please do not pay again; contact us if you do not receive a receipt.")
			);
		});
	}

	window.addEventListener("message", (event) => {
		if (!checkout_token || !event.data || event.data.eventName !== "helcim-pay-js-" + checkout_token) {
			return;
		}

		if (event.data.eventStatus === "SUCCESS") {
			confirm_payment(event.data.eventMessage);
		} else if (event.data.eventStatus === "ABORTED") {
			close_modal();
			set_busy(false);
			show_message(__("The payment was not approved. You can try again or use a different card."), true);
		} else if (event.data.eventStatus === "HIDE" && !confirming) {
			close_modal();
			set_busy(false);
		}
	});

	pay_button.addEventListener("click", start);
});
