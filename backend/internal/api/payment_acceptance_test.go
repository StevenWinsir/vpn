package api

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"golang.org/x/crypto/bcrypt"
	"gorm.io/gorm"
	"vpn/backend/internal/config"
	"vpn/backend/internal/maintenance"
	"vpn/backend/internal/model"
	"vpn/backend/internal/payment"
)

// shiftClock is real time plus an offset the browser test can move forward, so the gateway's
// 2-minute orders and the 3-minute local window can be crossed without waiting.
type shiftClock struct {
	mu     sync.Mutex
	offset time.Duration
}

func (c *shiftClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return time.Now().UTC().Add(c.offset)
}

func (c *shiftClock) Advance(d time.Duration) {
	c.mu.Lock()
	c.offset += d
	c.mu.Unlock()
}

// TestPaymentAcceptanceFixture serves the real API with the payment gateway enabled against
// the fake gateway of payment_harness_test.go (the document's behaviour, reachable from a
// browser), plus control endpoints for the Playwright specs. It only runs under
// scripts/test-payment-web.py.
func TestPaymentAcceptanceFixture(t *testing.T) {
	dir := os.Getenv("PAYMENT_ACCEPTANCE_DIR")
	if dir == "" {
		t.Skip("only run with the private payment acceptance driver")
	}
	origin, err := url.Parse(os.Getenv("PAYMENT_WEB_ORIGIN"))
	if !strings.HasPrefix(dir, "/tmp/vpn-payment-") || err != nil || origin.Scheme != "http" || origin.Hostname() != "127.0.0.1" || origin.Port() == "" || origin.Path != "" {
		t.Fatal("private fixture directory and loopback origin required")
	}
	db, cfg := newIsolatedNativeDatabase(t)
	clock := &shiftClock{}
	password, control := uuid.NewString(), uuid.NewString()
	hash, err := bcrypt.GenerateFromPassword([]byte(password), 10)
	if err != nil {
		t.Fatal(err)
	}
	emails := map[string]string{}
	// carol, dave and erin are for the account-settings specs (password change, deletion,
	// deletion blocked by a live order); root is an administrator, who cannot self-delete.
	// frank, gina and hank belong to the console spec (plan edit, deletion, manual confirmation);
	// ivan, judy, kyle, lena and boss (a second administrator) to the announcement, impersonation
	// and coupon specs, which publish announcements that must not reach the other specs' users.
	// themeroot (an administrator) and themea belong to the appearance spec (handoff_ui.md 6);
	// supportroot (an administrator), supporta and supportb to the support chat spec (handoff_ui.md 9);
	// ticketroot (an administrator), ticketa, ticketb and ticketc to the support ticket spec (handoff_ticket.md 15).
	// The ticket accounts come first, as the oldest rows: the console's user list shows the newest 20,
	// and the announcement spec finds kyle on that first page. The plan upgrade spec's accounts
	// (handoff_plans.md 15, round 2) are older still: upga holds monthly starter, upgb yearly starter,
	// upgc pro, upgd a test subscription, upge less than a day; upgf crosses a day boundary, upgg has a
	// pending order, upgh pays an upgrade with a line group lost and upgroot is the administrator.
	// The short-message spec's accounts (handoff_message.md 8) are the oldest of all: toasta signs in
	// and out, toastb has its session ended from another browser, toastdel deletes itself and
	// toastroot (an administrator) views toasta read-only and returns. The client download console
	// spec (handoff_download.md 7) has dlroot, an administrator, and dla, who may not open it.
	for _, kind := range []string{"dlroot", "dla", "toastroot", "toasta", "toastb", "toastdel", "upgroot", "upga", "upgb", "upgc", "upgd", "upge", "upgf", "upgg", "upgh"} {
		role := "user"
		if kind == "upgroot" || kind == "toastroot" || kind == "dlroot" {
			role = "admin"
		}
		u := model.User{ID: uuid.NewString(), Email: kind + "-" + uuid.NewString()[:8] + "@example.invalid", Name: "Pay " + kind, PasswordHash: string(hash), Role: role, Status: "active", AuthVersion: 1}
		if err = db.Create(&u).Error; err != nil {
			t.Fatal(err)
		}
		emails[kind] = u.Email
	}
	for _, kind := range []string{"ticketroot", "ticketa", "ticketb", "ticketc", "alice", "bob", "tester", "carol", "dave", "erin", "frank", "gina", "hank", "ivan", "judy", "kyle", "lena", "boss", "root", "themeroot", "themea", "supportroot", "supporta", "supportb"} {
		role := "user"
		if kind == "root" || kind == "boss" || kind == "themeroot" || kind == "supportroot" || kind == "ticketroot" {
			role = "admin"
		}
		u := model.User{ID: uuid.NewString(), Email: kind + "-" + uuid.NewString()[:8] + "@example.invalid", Name: "Pay " + kind, PasswordHash: string(hash), Role: role, Status: "active", AuthVersion: 1}
		if err = db.Create(&u).Error; err != nil {
			t.Fatal(err)
		}
		emails[kind] = u.Email
	}
	// The shop spec (yearly checkout, renewal, price change, rebuy) and the referral spec
	// (refa: a referrer who buys a plan, refd: one who never has a plan) use accounts of their own,
	// as does the user-page copy spec (copya never buys, copyb buys a plan; handoff_ui.md 4.6) and the
	// home page spec (homea only signs in; handoff_ui.md 8); supportdel deletes itself with the support
	// chat loaded (handoff_ui.md 9).
	for _, kind := range []string{"shopa", "shopb", "shopc", "shopd", "refa", "refd", "copya", "copyb", "homea", "supportdel"} {
		u := model.User{ID: uuid.NewString(), Email: kind + "-" + uuid.NewString()[:8] + "@example.invalid", Name: "Pay " + kind, PasswordHash: string(hash), Role: "user", Status: "active", AuthVersion: 1}
		if err = db.Create(&u).Error; err != nil {
			t.Fatal(err)
		}
		emails[kind] = u.Email
	}
	// The referral spec registers new accounts through the real code flow: mail goes to the
	// in-process capture Mailer and codes are read back only through the control-token endpoint.
	cfg = withTestMail(cfg)
	mail := newMailHarness(db, cfg, clock.Now)
	mail.worker.Poll = 200 * time.Millisecond
	mailCtx, stopMail := context.WithCancel(context.Background())
	mailDone := make(chan struct{})
	go func() { defer close(mailDone); mail.worker.Run(mailCtx) }()
	defer func() { stopMail(); <-mailDone }()
	gw := newFakeGateway(t, gatewayName, "test-only-gateway-secret", clock.Now)
	cfg.Origins = []string{origin.String()}
	cfg.WebsiteBaseURL = origin.String()
	cfg.Payment = config.Payment{Enabled: true, GatewayURL: gw.server.URL, Channel: gatewayName, Secret: "test-only-gateway-secret",
		NotifyURL: "https://api.pay-test.example/api/v1/payments/notify", NotifyAllowed: []netip.Prefix{netip.MustParsePrefix("127.0.0.1/32")},
		ToleranceCents: 50, MaxPending: 5, PendingWindow: 180 * time.Second,
		TestPrice: true, TestPriceCents: 1, TestEmails: []string{emails["tester"]}}
	now := clock.Now()
	past, future := now.Add(-24*time.Hour), now.Add(24*time.Hour)
	admin := uuid.NewString()
	for _, c := range []model.Coupon{
		{ID: uuid.NewString(), Code: "SAVE20", DiscountType: model.DiscountPercent, PercentOff: 20, PlanIDs: "[]", PerUserLimit: 1, Enabled: true},
		{ID: uuid.NewString(), Code: "ONLYMAX", DiscountType: model.DiscountPercent, PercentOff: 50, PlanIDs: `["max"]`, PerUserLimit: 1, Enabled: true},
		{ID: uuid.NewString(), Code: "USEDUP", DiscountType: model.DiscountAmount, AmountOffCents: 500, PlanIDs: "[]", MaxUses: 1, UsedCount: 1, PerUserLimit: 1, Enabled: true},
		{ID: uuid.NewString(), Code: "OLDCODE", DiscountType: model.DiscountAmount, AmountOffCents: 500, PlanIDs: "[]", EndsAt: &past, PerUserLimit: 1, Enabled: true},
		{ID: uuid.NewString(), Code: "FUTURE", DiscountType: model.DiscountAmount, AmountOffCents: 500, PlanIDs: "[]", StartsAt: &future, PerUserLimit: 1, Enabled: true},
	} {
		c.CreatedBy, c.Version, c.CreatedAt, c.UpdatedAt = admin, 1, now, now
		if err = db.Create(&c).Error; err != nil {
			t.Fatal(err)
		}
	}
	// Client downloads (handoff_download.md round 3): Android arm64-v8a is published, nothing else,
	// as the .env variables used to say; /fixture/downloads switches between the sets the specs need.
	if err = seedFixtureDownloads(db, "base", now); err != nil {
		t.Fatal(err)
	}
	router := newServerAt(db, cfg, mail.service, clock.Now)
	stop := make(chan struct{})
	reconciler := &Server{db: db, cfg: cfg, clock: clock.Now}
	// The maintenance loop's ticket expiry pass, every second instead of every ten minutes, on the
	// fixture's clock (handoff_ticket.md 15, round 2). Only that pass: the others would act on the
	// payment specs' shifted clock.
	sweeper := maintenance.New(db, cfg.Schema)
	sweeper.Now, sweeper.Tickets, sweeper.Logf = clock.Now, time.Second, t.Logf
	go func() {
		ticker := time.NewTicker(time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-stop:
				return
			case <-ticker.C:
				_, _ = reconciler.reconcilePayments(t.Context())
				// The referral worker of cmd/api, driven on the fixture's clock.
				_, _ = reconciler.processReferrals(t.Context())
				_, _ = sweeper.PruneTickets(t.Context())
			}
		}
	}()
	defer close(stop)
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/fixture/") {
			router.ServeHTTP(w, r)
			return
		}
		if r.Header.Get("X-Acceptance-Control") != control {
			w.WriteHeader(403)
			return
		}
		reply := func(v any) {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(v)
		}
		switch r.URL.Path {
		case "/fixture/mail":
			msgs := mail.box.to(r.URL.Query().Get("to"))
			code, ok := "", false
			if len(msgs) > 0 {
				code, ok = codeIn(msgs[len(msgs)-1])
			}
			if !ok {
				w.WriteHeader(404)
				return
			}
			reply(map[string]any{"code": code, "count": len(msgs)})
		case "/fixture/advance":
			seconds, _ := strconv.Atoi(r.URL.Query().Get("seconds"))
			clock.Advance(time.Duration(seconds) * time.Second)
			w.WriteHeader(204)
		case "/fixture/orders":
			var rows []model.Order
			var owner model.User
			if e := db.First(&owner, "email = ?", r.URL.Query().Get("email")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			if e := db.Where("user_id = ?", owner.ID).Order("created_at asc").Find(&rows).Error; e != nil {
				w.WriteHeader(500)
				return
			}
			out := []map[string]any{}
			for _, o := range rows {
				trade := ""
				if o.TradeNo != nil {
					trade = *o.TradeNo
				}
				out = append(out, map[string]any{"id": o.ID, "trade_no": trade, "status": o.Status, "pay_type": o.PayType, "amount_cents": o.AmountCents, "paid_cents": o.PaidCents, "price_source": o.PriceSource, "coupon_code": o.CouponCode, "review_reason": o.ReviewReason, "kind": o.Kind,
					"upgrade_traffic_bytes": o.UpgradeTrafficBytes})
			}
			reply(out)
		case "/fixture/subscription":
			var sub model.Subscription
			var owner model.User
			if e := db.First(&owner, "email = ?", r.URL.Query().Get("email")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			if e := db.First(&sub, "user_id = ?", owner.ID).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			reply(map[string]any{"plan_id": sub.PlanID, "starts_at": sub.StartsAt, "expires_at": sub.ExpiresAt, "traffic_limit_bytes": sub.TrafficLimitBytes, "is_test": sub.IsTest,
				"max_devices": sub.MaxDevices, "allow_dedicated": sub.AllowDedicated,
				"quota_cycle_days": sub.QuotaCycleDays, "quota_cycle_bytes": sub.QuotaCycleBytes, "quota_cycle_starts_at": sub.QuotaCycleStartsAt})
		case "/fixture/user":
			// Account state for the account specs: whether the row exists, its status and
			// how many rows of every account-owned table remain.
			var owner model.User
			email := r.URL.Query().Get("email")
			if e := db.First(&owner, "email = ?", email).Error; e != nil {
				reply(map[string]any{"exists": false})
				return
			}
			counts := map[string]int64{}
			for _, tbl := range accountTables {
				if tbl.name != "users" {
					var n int64
					db.Model(tbl.model).Where(tbl.where, owner.ID).Count(&n)
					counts[tbl.name] = n
				}
			}
			reply(map[string]any{"exists": true, "status": owner.Status, "auth_version": owner.AuthVersion, "rows": counts})
		case "/fixture/pending-order":
			// A live gateway order for the account, as if it had just been placed.
			var owner model.User
			if e := db.First(&owner, "email = ?", r.URL.Query().Get("email")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			expires := clock.Now().Add(150 * time.Second)
			trade := clock.Now().Format("20060102") + strings.ReplaceAll(uuid.NewString(), "-", "")[:12]
			order := model.Order{ID: uuid.NewString(), UserID: owner.ID, IdempotencyKey: uuid.NewString(), PlanID: "pro", PlanName: "进阶计划", PriceCents: 3990, DurationDays: 30, TrafficBytes: gib,
				Status: model.OrderPending, Provider: "gateway", CreatedAt: clock.Now(), TradeNo: &trade, PayType: payment.TypeWeChat, AmountCents: 3990, ListPriceCents: 3990, ExpiresAt: &expires}
			if e := db.Omit("User").Create(&order).Error; e != nil {
				w.WriteHeader(500)
				return
			}
			w.WriteHeader(204)
		case "/fixture/review-order":
			// An order waiting for an administrator, as after a callback from an unknown address.
			var owner model.User
			if e := db.First(&owner, "email = ?", r.URL.Query().Get("email")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			trade := clock.Now().Format("20060102") + strings.ReplaceAll(uuid.NewString(), "-", "")[:12]
			paid := int64(3990)
			order := model.Order{ID: uuid.NewString(), UserID: owner.ID, IdempotencyKey: uuid.NewString(), PlanID: "pro", PlanName: "进阶计划", PriceCents: 3990, DurationDays: 30, TrafficBytes: gib,
				Status: model.OrderReview, ReviewReason: model.ReviewUnverifiedSource, Provider: "gateway", CreatedAt: clock.Now(), TradeNo: &trade, PayType: payment.TypeWeChat, AmountCents: 3990, ListPriceCents: 3990,
				PaidCents: &paid, PriceSource: priceList}
			note := model.PaymentNotification{ID: uuid.NewString(), TradeNo: trade, OrderID: &order.ID, MoneyText: "39.90", TradeStatus: payment.TradeSuccess, Name: "进阶计划", SourceIP: "203.0.113.77", Result: model.NotifyReview, ReceivedAt: clock.Now()}
			if e := db.Omit("User").Create(&order).Error; e != nil || db.Create(&note).Error != nil {
				w.WriteHeader(500)
				return
			}
			reply(map[string]any{"id": order.ID, "trade_no": trade})
		case "/fixture/upgrade-seed":
			// A subscription in its period for the plan upgrade spec, placed on the fixture's clock
			// when the spec needs it: it started elapsed seconds ago and ends in remaining seconds,
			// paid by one gateway order covering exactly that period (cycle=yearly: a refreshing
			// allowance at the yearly price; test=1: a test subscription with no order).
			q := r.URL.Query()
			var owner model.User
			var plan model.Plan
			if db.First(&owner, "email = ?", q.Get("email")).Error != nil || db.First(&plan, "id = ?", q.Get("plan")).Error != nil {
				w.WriteHeader(404)
				return
			}
			elapsed, e1 := strconv.Atoi(q.Get("elapsed"))
			remaining, e2 := strconv.Atoi(q.Get("remaining"))
			if e1 != nil || e2 != nil || elapsed < 0 || remaining < 1 {
				w.WriteHeader(400)
				return
			}
			now := clock.Now()
			starts, expires := now.Add(-time.Duration(elapsed)*time.Second), now.Add(time.Duration(remaining)*time.Second)
			yearly, test := q.Get("cycle") == model.CycleYearly, q.Get("test") == "1"
			sub := model.Subscription{ID: uuid.NewString(), UserID: owner.ID, PlanID: plan.ID, PlanName: plan.Name, StartsAt: starts, ExpiresAt: expires, TrafficLimitBytes: plan.TrafficBytes,
				MaxDevices: plan.MaxDevices, AllowDedicated: plan.AllowDedicated, IsTest: test, Version: 1}
			cycle := model.CycleMonthly
			terms, e := termsFor(plan, model.CycleMonthly, 0)
			if yearly {
				global, ge := globalDiscount(db)
				if terms, e = termsFor(plan, model.CycleYearly, global); ge != nil {
					e = ge
				}
				cycle, sub.QuotaCycleDays, sub.QuotaCycleBytes, sub.QuotaCycleStartsAt = model.CycleYearly, 30, plan.TrafficBytes, &starts
			}
			if e != nil || db.Omit("User", "Plan").Create(&sub).Error != nil {
				w.WriteHeader(500)
				return
			}
			if !test {
				trade := now.Format("20060102") + strings.ReplaceAll(uuid.NewString(), "-", "")[:12]
				cents, devices, dedicated := terms.PriceCents, plan.MaxDevices, plan.AllowDedicated
				order := model.Order{ID: uuid.NewString(), UserID: owner.ID, IdempotencyKey: uuid.NewString(), PlanID: plan.ID, PlanName: plan.Name, PriceCents: cents, DurationDays: terms.DurationDays,
					TrafficBytes: plan.TrafficBytes, Status: model.OrderPaid, Provider: "gateway", CreatedAt: starts, PaidAt: &starts, TradeNo: &trade, PayType: payment.TypeWeChat,
					AmountCents: cents, ListPriceCents: cents, OriginalCents: terms.OriginalCents, PaidCents: &cents, PriceSource: priceList, Kind: model.OrderKindPurchase,
					BillingCycle: cycle, CycleDiscountPercent: terms.DiscountPercent, EntMaxDevices: &devices, EntAllowDedicated: &dedicated, CoversFrom: &starts, CoversTo: &expires}
				if yearly {
					order.QuotaCycleDays, order.QuotaCycleBytes = 30, plan.TrafficBytes
				}
				if db.Omit("User").Create(&order).Error != nil {
					w.WriteHeader(500)
					return
				}
			}
			w.WriteHeader(204)
		case "/fixture/node-group":
			// A line group only the listed plans can use (create), removed again by name (delete),
			// so an upgrade quote names a line the customer would lose.
			q := r.URL.Query()
			if q.Get("action") == "delete" {
				if db.Where("name = ?", q.Get("name")).Delete(&model.NodeGroup{}).Error != nil {
					w.WriteHeader(500)
					return
				}
				w.WriteHeader(204)
				return
			}
			plans, _ := json.Marshal(strings.Split(q.Get("plans"), ","))
			group := model.NodeGroup{ID: uuid.NewString(), Name: q.Get("name"), Region: "HK", LineType: "direct", RatePermille: 1000, PlanIDs: string(plans), Enabled: true, Sort: 999,
				CreatedAt: clock.Now(), UpdatedAt: clock.Now()}
			if group.Name == "" || db.Create(&group).Error != nil {
				w.WriteHeader(500)
				return
			}
			w.WriteHeader(204)
		case "/fixture/audit":
			// The newest administrator audit entry of an action, with its detail.
			var row model.AdminAudit
			if e := db.Where("action = ?", r.URL.Query().Get("action")).Order("version desc, created_at desc").First(&row).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			reply(map[string]any{"actor_id": row.ActorID, "version": row.Version, "detail": json.RawMessage(row.Detail)})
		case "/fixture/downloads":
			// empty: no entry at all (the console spec starts from nothing); base: the published
			// Android build every other spec expects; multi: several platforms and architectures
			// for the download page spec; linux: the Linux card and its server commands.
			if e := seedFixtureDownloads(db, r.URL.Query().Get("set"), clock.Now()); e != nil {
				w.WriteHeader(400)
				return
			}
			w.WriteHeader(204)
		case "/fixture/archive-announcements":
			// Cleanup for the announcement spec: a failed run must not leave notices that
			// block every later spec's pages.
			if e := db.Model(&model.Announcement{}).Where("status = ?", model.AnnouncementPublished).Update("status", model.AnnouncementArchived).Error; e != nil {
				w.WriteHeader(500)
				return
			}
			w.WriteHeader(204)
		case "/fixture/coupon-used":
			// A coupon an order has used: lena holds a paid order that references it.
			var coupon model.Coupon
			var owner model.User
			if e := db.First(&coupon, "code = ?", r.URL.Query().Get("code")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			if e := db.First(&owner, "email = ?", r.URL.Query().Get("email")).Error; e != nil {
				w.WriteHeader(404)
				return
			}
			paid, trade := clock.Now(), clock.Now().Format("20060102")+strings.ReplaceAll(uuid.NewString(), "-", "")[:12]
			order := model.Order{ID: uuid.NewString(), UserID: owner.ID, IdempotencyKey: uuid.NewString(), PlanID: "pro", PlanName: "进阶计划", PriceCents: 3190, DurationDays: 30, TrafficBytes: gib,
				Status: model.OrderPaid, Provider: "gateway", CreatedAt: paid, PaidAt: &paid, TradeNo: &trade, PayType: payment.TypeWeChat, AmountCents: 3190, ListPriceCents: 3990, DiscountCents: 800,
				CouponID: &coupon.ID, CouponCode: coupon.Code, PriceSource: priceList}
			if e := db.Omit("User").Create(&order).Error; e != nil || db.Model(&coupon).Update("used_count", 1).Error != nil {
				w.WriteHeader(500)
				return
			}
			w.WriteHeader(204)
		case "/fixture/ticket-expiry":
			// Test-only: moves a ticket's deletion time to now + seconds (negative: already
			// expired), so the ticket spec can show the three-day notice and the expiry sweep.
			seconds, e := strconv.Atoi(r.URL.Query().Get("seconds"))
			if e != nil {
				w.WriteHeader(400)
				return
			}
			res := db.Model(&model.Ticket{}).Where("id = ?", r.URL.Query().Get("id")).Update("expires_at", clock.Now().Add(time.Duration(seconds)*time.Second))
			if res.Error != nil || res.RowsAffected != 1 {
				w.WriteHeader(404)
				return
			}
			w.WriteHeader(204)
		case "/fixture/ticket":
			// Whether a ticket row still exists, and how many messages it has.
			var n, messages int64
			id := r.URL.Query().Get("id")
			if e := db.Model(&model.Ticket{}).Where("id = ?", id).Count(&n).Error; e != nil {
				w.WriteHeader(500)
				return
			}
			db.Model(&model.TicketMessage{}).Where("ticket_id = ?", id).Count(&messages)
			reply(map[string]any{"exists": n == 1, "messages": messages})
		case "/fixture/purge":
			res, e := (&Server{db: db, cfg: cfg, clock: clock.Now}).purgeDeletedAccounts(t.Context())
			if e != nil {
				w.WriteHeader(500)
				return
			}
			reply(map[string]any{"purged": res.Purged, "waiting": res.Waiting, "failed": len(res.Failed)})
		case "/fixture/pay":
			// The customer pays at the gateway and the gateway sends its callback to the
			// API from a loopback address (the fixture's allow-list). money overrides the
			// callback amount in cents to simulate a short payment; callback=none pays at
			// the gateway without calling back (a callback that is late or lost).
			trade := r.URL.Query().Get("trade_no")
			gw.mu.Lock()
			o := gw.orders[trade]
			gw.mu.Unlock()
			if o == nil {
				w.WriteHeader(404)
				return
			}
			gw.markPaid(o)
			if r.URL.Query().Get("callback") == "none" {
				w.WriteHeader(204)
				return
			}
			cents := o.Cents
			if v, e := strconv.ParseInt(r.URL.Query().Get("money"), 10, 64); e == nil {
				cents = v
			}
			body := fmt.Sprintf(`{"trade_no":%q,"name":%q,"money":%s,"trade_status":%q}`, o.TradeNo, o.Name, payment.FormatAmount(cents), payment.TradeSuccess)
			resp, e := http.Post(server.URL+"/api/v1/payments/notify", "application/json", strings.NewReader(body))
			if e != nil {
				w.WriteHeader(502)
				return
			}
			_ = resp.Body.Close()
			w.WriteHeader(204)
		default:
			w.WriteHeader(404)
		}
	}))
	defer server.Close()
	metadata := map[string]any{"api": server.URL, "gateway": gw.server.URL, "password": password, "control": control, "emails": emails}
	data, _ := json.Marshal(metadata)
	if err = os.WriteFile(filepath.Join(dir, "fixture.json"), data, 0600); err != nil {
		t.Fatal(err)
	}
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	deadline := time.NewTimer(20 * time.Minute)
	defer deadline.Stop()
	for {
		select {
		case <-ticker.C:
			if _, e := os.Stat(filepath.Join(dir, "stop")); e == nil {
				return
			}
		case <-deadline.C:
			t.Fatal("payment acceptance driver did not stop fixture")
		}
	}
}

// fixtureDownloads are the download entries of the browser fixture, by set. Every address is on
// downloads.example.test, which nothing fetches.
func fixtureDownloads(set string) ([]model.ClientDownload, bool) {
	hash := func(b string) *string { v := strings.Repeat(b, 32); return &v }
	size := func(n int64) *int64 { return &n }
	text := func(v string) *string { return &v }
	android := model.ClientDownload{Platform: "android", Arch: "arm64-v8a", Format: "apk", AppVersion: "1.2.3",
		URL: "https://downloads.example.test/AsterLink-1.2.3-android-arm64-v8a.apk", SHA256: hash("ab"), SizeBytes: size(48128121),
		SigningCertSHA256: hash("f5"), Published: true}
	switch set {
	case "empty":
		return nil, true
	case "base":
		return []model.ClientDownload{android}, true
	case "multi":
		return []model.ClientDownload{
			{Platform: "windows", Arch: "x64", Format: "exe", AppVersion: "1.2.3", URL: "https://downloads.example.test/AsterLink-Setup-x64-1.2.3.exe",
				SHA256: hash("01"), SizeBytes: size(73400320), Published: true},
			{Platform: "windows", Arch: "arm64", Format: "exe", AppVersion: "1.2.4", URL: "https://downloads.example.test/AsterLink-Setup-arm64-1.2.4.exe",
				SHA256: hash("02"), SizeBytes: size(70254592), Published: true},
			{Platform: "macos", Arch: "arm64", Format: "dmg", AppVersion: "1.2.3", URL: "https://downloads.example.test/AsterLink-1.2.3-arm64.dmg",
				SHA256: hash("03"), SizeBytes: size(83886080), Published: true},
			// Not published: the page must not show it, and its path leads back to the card.
			{Platform: "macos", Arch: "x64", Format: "dmg", AppVersion: "1.2.3", URL: "https://downloads.example.test/AsterLink-1.2.3-x64.dmg",
				SHA256: hash("04"), Published: false},
			android,
			{Platform: "android", Arch: "armeabi-v7a", Format: "apk", AppVersion: "1.2.3", URL: "https://downloads.example.test/AsterLink-1.2.3-android-armeabi-v7a.apk",
				SHA256: hash("05"), SizeBytes: size(45088768), SigningCertSHA256: hash("f5"), Published: true},
			{Platform: "ios", Arch: "arm64", Format: "ipa", AppVersion: "1.2.3", URL: "https://downloads.example.test/AsterLink-1.2.3.ipa?sig=a&b=c",
				SHA256: hash("06"), SizeBytes: size(52428800), BundleID: text("com.example.asterlink"), Published: true},
			{Platform: "ios", Arch: "arm64", Format: "testflight", AppVersion: "1.2.3", URL: "https://testflight.apple.com/join/AbCdEf", Published: true},
		}, true
	case "linux":
		// handoff_linux.md round 8: the Linux card with its server commands; arm64 has a deb only,
		// and the arm64 rpm is not published (its path must not lead anywhere).
		linux := func(arch, format, b string, bytes int64, published bool) model.ClientDownload {
			return model.ClientDownload{Platform: "linux", Arch: arch, Format: format, AppVersion: "1.0.0",
				URL: "https://downloads.example.test/AsterLink-1.0.0-linux-" + arch + "." + format, SHA256: hash(b), SizeBytes: size(bytes), Published: published}
		}
		return []model.ClientDownload{android,
			linux("x64", "deb", "a1", 54358668, true), linux("x64", "rpm", "a2", 54368764, true), linux("x64", "tar.gz", "a3", 60311210, true),
			linux("arm64", "deb", "a4", 48258738, true), linux("arm64", "rpm", "a5", 48268488, false)}, true
	}
	return nil, false
}

func seedFixtureDownloads(db *gorm.DB, set string, now time.Time) error {
	rows, ok := fixtureDownloads(set)
	if !ok {
		return fmt.Errorf("unknown download set %q", set)
	}
	return db.Transaction(func(tx *gorm.DB) error {
		if err := tx.Where("1 = 1").Delete(&model.ClientDownload{}).Error; err != nil {
			return err
		}
		for _, row := range rows {
			row.ID, row.Version, row.ReleasedAt, row.CreatedAt, row.UpdatedAt = uuid.NewString(), 1, now, now, now
			if err := tx.Select("*").Create(&row).Error; err != nil {
				return err
			}
		}
		return nil
	})
}
