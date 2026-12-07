/* WARNING: Script requires that SQLITE_DBCONFIG_DEFENSIVE be disabled */
PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE agent_runs (
	id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40), 
	incident_id VARCHAR(40), 
	origin VARCHAR(32) NOT NULL, 
	model VARCHAR(160) NOT NULL, 
	task TEXT NOT NULL, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	stop_reason VARCHAR(32), 
	input_tokens INTEGER NOT NULL, 
	output_tokens INTEGER NOT NULL, 
	tool_calls INTEGER NOT NULL, 
	error TEXT NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE audit_events (
	id INTEGER NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	case_id VARCHAR(40), 
	actor VARCHAR(100) NOT NULL, 
	action VARCHAR(100) NOT NULL, 
	detail JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
INSERT INTO audit_events VALUES(1,'test',NULL,'athena.yaml','user.seeded','{"user_id": "lead"}','2026-11-24 08:14:45.705566');
INSERT INTO audit_events VALUES(2,'test',NULL,'athena.yaml','user.seeded','{"user_id": "agent"}','2026-11-24 08:14:45.706549');
INSERT INTO audit_events VALUES(3,'test',NULL,'athena.yaml','user.seeded','{"user_id": "junior"}','2026-11-24 08:14:45.708561');
INSERT INTO audit_events VALUES(4,'test',NULL,'athena.yaml','user.seeded','{"user_id": "cto"}','2026-11-24 08:14:45.710049');
INSERT INTO audit_events VALUES(5,'test',NULL,'athena.yaml','user.seeded','{"user_id": "sec"}','2026-11-24 08:14:45.711126');
INSERT INTO audit_events VALUES(6,'test',NULL,'seed','user.created','{"user_id": "ada", "email": "ada@example.com", "role": "admin", "max_level": 5}','2026-11-24 08:14:46.582952');
INSERT INTO audit_events VALUES(7,'test',NULL,'ada','user.password_changed','{"user_id": "ada"}','2026-11-24 08:14:46.589990');
INSERT INTO audit_events VALUES(8,'test',NULL,'seed','user.created','{"user_id": "sue", "email": "sue@example.com", "role": "support_engineer", "max_level": 3}','2026-11-24 08:14:46.593069');
INSERT INTO audit_events VALUES(9,'test',NULL,'sue','user.password_changed','{"user_id": "sue"}','2026-11-24 08:14:46.600703');
INSERT INTO audit_events VALUES(10,'test',NULL,'seed','user.created','{"user_id": "eli", "email": "eli@example.com", "role": "engineer", "max_level": 0}','2026-11-24 08:14:46.602876');
INSERT INTO audit_events VALUES(11,'test',NULL,'eli','user.password_changed','{"user_id": "eli"}','2026-11-24 08:14:46.606944');
INSERT INTO audit_events VALUES(12,'test',NULL,'seed','user.created','{"user_id": "ops", "email": "ops@example.com", "role": "operator", "max_level": 0}','2026-11-24 08:14:46.612829');
INSERT INTO audit_events VALUES(13,'test',NULL,'ops','user.password_changed','{"user_id": "ops"}','2026-11-24 08:14:46.617190');
INSERT INTO audit_events VALUES(14,'test','case_fd6849eda56e','desk','case.created','{"event_id": "evt_655122062340"}','2026-11-24 08:14:46.642768');
INSERT INTO audit_events VALUES(15,'test','case_fd6849eda56e','policy:auto_acknowledge','draft.created','{"draft_id": "drf_825b55c57925", "kind": "ack", "revision": 1, "level": 2}','2026-11-24 08:14:46.658747');
INSERT INTO audit_events VALUES(16,'test','case_fd6849eda56e','policy','dispatch.sent','{"draft_id": "drf_825b55c57925", "kind": "ack", "provider_ref": "ref-1"}','2026-11-24 08:14:46.671921');
INSERT INTO audit_events VALUES(17,'test','case_fd6849eda56e','desk','case.message','{"event_id": "evt_98e1b78fd138"}','2026-11-24 08:14:46.693567');
INSERT INTO audit_events VALUES(18,'test','case_fd6849eda56e','athena','draft.created','{"draft_id": "drf_3be57687291f", "kind": "reply", "revision": 1, "level": 3}','2026-11-24 08:14:46.701678');
INSERT INTO audit_events VALUES(19,'test','case_9beb28b01a00','desk','case.created','{"event_id": "evt_389d31acaed2"}','2026-11-24 08:14:46.707252');
INSERT INTO audit_events VALUES(20,'test','case_9beb28b01a00','policy:auto_acknowledge','draft.created','{"draft_id": "drf_fc23ba4b054e", "kind": "ack", "revision": 1, "level": 2}','2026-11-24 08:14:46.713715');
INSERT INTO audit_events VALUES(21,'test','case_9beb28b01a00','policy','dispatch.sent','{"draft_id": "drf_fc23ba4b054e", "kind": "ack", "provider_ref": "ref-2"}','2026-11-24 08:14:46.722817');
INSERT INTO audit_events VALUES(22,'test','case_9beb28b01a00','athena','draft.created','{"draft_id": "drf_5154f1ac6ac6", "kind": "info_request", "revision": 1, "level": 3}','2026-11-24 08:14:46.729142');
INSERT INTO audit_events VALUES(23,'test','case_9beb28b01a00','lead','draft.approved','{"draft_id": "drf_5154f1ac6ac6", "revision": 1, "via": "web"}','2026-11-24 08:14:46.736615');
INSERT INTO audit_events VALUES(24,'test','case_9beb28b01a00','lead','dispatch.sent','{"draft_id": "drf_5154f1ac6ac6", "kind": "info_request", "provider_ref": "ref-3"}','2026-11-24 08:14:46.748724');
INSERT INTO audit_events VALUES(25,'test','case_1a66121a61db','desk','case.created','{"event_id": "evt_3336c5bba0a1"}','2026-11-24 08:14:46.754314');
INSERT INTO audit_events VALUES(26,'test','case_1a66121a61db','policy:auto_acknowledge','draft.created','{"draft_id": "drf_f50908b39d8b", "kind": "ack", "revision": 1, "level": 2}','2026-11-24 08:14:46.757750');
INSERT INTO audit_events VALUES(27,'test','case_1a66121a61db','policy','dispatch.sent','{"draft_id": "drf_f50908b39d8b", "kind": "ack", "provider_ref": "ref-4"}','2026-11-24 08:14:46.764976');
INSERT INTO audit_events VALUES(28,'test','case_1a66121a61db','seed','case.resolved','{"root_cause": "Expired certificate", "evidence": ["https check passes"]}','2026-11-24 08:14:46.769842');
INSERT INTO audit_events VALUES(29,'test','case_1a66121a61db','supervisor','draft.created','{"draft_id": "drf_4b1765b44fbb", "kind": "followup", "revision": 1, "level": 3}','2026-11-24 08:14:46.780232');
INSERT INTO audit_events VALUES(30,'test','case_1a66121a61db','lead','draft.approved','{"draft_id": "drf_4b1765b44fbb", "revision": 1, "via": "web"}','2026-11-24 08:14:46.814671');
INSERT INTO audit_events VALUES(31,'test','case_1a66121a61db','lead','dispatch.sent','{"draft_id": "drf_4b1765b44fbb", "kind": "followup", "provider_ref": "ref-5"}','2026-11-24 08:14:46.822007');
INSERT INTO audit_events VALUES(32,'test','case_1a66121a61db','supervisor','draft.created','{"draft_id": "drf_3255e1b229a5", "kind": "followup", "revision": 1, "level": 3}','2026-11-24 08:14:46.827104');
INSERT INTO audit_events VALUES(33,'test','case_1a66121a61db','lead','draft.approved','{"draft_id": "drf_3255e1b229a5", "revision": 1, "via": "web"}','2026-11-24 08:14:46.852389');
INSERT INTO audit_events VALUES(34,'test','case_1a66121a61db','lead','dispatch.sent','{"draft_id": "drf_3255e1b229a5", "kind": "followup", "provider_ref": "ref-6"}','2026-11-24 08:14:46.861290');
INSERT INTO audit_events VALUES(35,'test','case_1a66121a61db','supervisor','case.closed','{"reason": "follow-ups complete, no reply"}','2026-11-24 08:14:46.867377');
CREATE TABLE customers (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	email VARCHAR(320), 
	external_ids JSON NOT NULL, 
	meta JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
INSERT INTO customers VALUES('cus_71cb01eef5f9','test','Priya Raman','priya@example.com','{}','{}','2026-11-24 08:14:46.629545');
INSERT INTO customers VALUES('cus_bfbdba715943','test','Ravi Kumar','ravi@example.com','{}','{}','2026-11-24 08:14:46.703374');
INSERT INTO customers VALUES('cus_a3d6bcec5179','test','Mia Chen','mia@example.com','{}','{}','2026-11-24 08:14:46.750976');
CREATE TABLE dev_issues (
	id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40) NOT NULL, 
	url VARCHAR(500) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	owner VARCHAR(100), 
	next_update_due DATETIME, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE drafts (
	id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40), 
	incident_id VARCHAR(40), 
	thread_key VARCHAR(120) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	revision INTEGER NOT NULL, 
	connector VARCHAR(64), 
	destination VARCHAR(300), 
	subject VARCHAR(500), 
	body TEXT NOT NULL, 
	internal_summary TEXT NOT NULL, 
	evidence JSON NOT NULL, 
	confidence FLOAT, 
	action JSON, 
	required_level INTEGER NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	meta JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
INSERT INTO drafts VALUES('drf_825b55c57925','case_fd6849eda56e',NULL,'case_fd6849eda56e:ack','ack',1,'desk','ta',NULL,unistr('Hi Priya,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_fd6849eda56e) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'','[]',NULL,'null',2,'sent','b7a6fbc53bb572fbc2ecde76d9d5a4b737d407ad7739e46af8d93aa0b38b5727','policy:auto_acknowledge','{}','2026-11-24 08:14:46.657456');
INSERT INTO drafts VALUES('drf_3be57687291f','case_fd6849eda56e',NULL,'case_fd6849eda56e:reply','reply',1,'desk','ta',NULL,'Hi Priya, quiz export needs the Pro plan.','','["kb: exporting quizzes"]',NULL,'null',3,'pending','2e656a8057da7c7b0cd374cb822687de644a6da998435831771e9fb78265a114','athena','{}','2026-11-24 08:14:46.700274');
INSERT INTO drafts VALUES('drf_fc23ba4b054e','case_9beb28b01a00',NULL,'case_9beb28b01a00:ack','ack',1,'desk','tb',NULL,unistr('Hi Ravi,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_9beb28b01a00) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'','[]',NULL,'null',2,'sent','e64404c2bda1b8db32fbf49a8c0d7e69b1fc62dec57ed51cac2310be3e432308','policy:auto_acknowledge','{}','2026-11-24 08:14:46.712254');
INSERT INTO drafts VALUES('drf_5154f1ac6ac6','case_9beb28b01a00',NULL,'case_9beb28b01a00:info_request','info_request',1,'desk','tb',NULL,'Which browser are you using?','','[]',NULL,'null',3,'sent','358d1499431de5deddd7720a65b1d2c2a31be0973ebd0b56a48973d912a0ab43','athena','{}','2026-11-24 08:14:46.727165');
INSERT INTO drafts VALUES('drf_f50908b39d8b','case_1a66121a61db',NULL,'case_1a66121a61db:ack','ack',1,'desk','tc',NULL,unistr('Hi Mia,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_1a66121a61db) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'','[]',NULL,'null',2,'sent','a00684ea3678cea47d405eb61bfd02df95bab3f9e556aab6a5b021aa2e96c87c','policy:auto_acknowledge','{}','2026-11-24 08:14:46.757167');
INSERT INTO drafts VALUES('drf_4b1765b44fbb','case_1a66121a61db',NULL,'case_1a66121a61db:followup:1','followup',1,'desk','tc',NULL,unistr('Hi Mia,\u000a\u000aJust checking in on "Help" (case_1a66121a61db). Is everything still working as expected since our fix? If anything has come back or something new has come up, reply here and we''ll pick it up right away.\u000a\u000a— Support Team'),'Scheduled follow-up 1/2 after resolution.','[]',NULL,'null',3,'sent','0f78e45a14940241da91e019a285caf559b390a86d76768a78f1b4417d88ffbd','supervisor','{"stage": 1}','2026-11-24 08:14:46.779604');
INSERT INTO drafts VALUES('drf_3255e1b229a5','case_1a66121a61db',NULL,'case_1a66121a61db:followup:2','followup',1,'desk','tc',NULL,unistr('Hi Mia,\u000a\u000aA final check on "Help" (case_1a66121a61db). If everything is still working, there''s nothing you need to do and we''ll close this out. If you need anything else, just reply to this message.\u000a\u000a— Support Team'),'Scheduled follow-up 2/2 after resolution.','[]',NULL,'null',3,'sent','3d090dedac4d79d7fd1584646af6195638676a010c107c5a0758cd261e9b0df6','supervisor','{"stage": 2}','2026-11-24 08:14:46.825870');
CREATE TABLE events (
	id VARCHAR(64) NOT NULL, 
	event_type VARCHAR(100) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	source VARCHAR(64) NOT NULL, 
	idempotency_key VARCHAR(300) NOT NULL, 
	correlation_id VARCHAR(300), 
	case_id VARCHAR(40), 
	payload JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (idempotency_key)
);
INSERT INTO events VALUES('evt_655122062340','case.message.received','test','desk','desk:a1',NULL,'case_fd6849eda56e','{"thread_ref": "ta", "subject": "Help", "body": "Quiz export does nothing", "customer": {"name": "Priya Raman", "email": "priya@example.com"}, "product": "Klasio"}','2026-11-24 08:14:46.625564');
INSERT INTO events VALUES('evt_98e1b78fd138','case.message.received','test','desk','desk:a2',NULL,'case_fd6849eda56e','{"thread_ref": "ta", "subject": "Help", "body": "Still nothing, and the class is tomorrow", "customer": {"name": "Priya Raman", "email": "priya@example.com"}, "product": "Klasio"}','2026-11-24 08:14:46.684097');
INSERT INTO events VALUES('evt_389d31acaed2','case.message.received','test','desk','desk:b1',NULL,'case_9beb28b01a00','{"thread_ref": "tb", "subject": "Help", "body": "Login page is blank", "customer": {"name": "Ravi Kumar", "email": "ravi@example.com"}, "product": "Klasio"}','2026-11-24 08:14:46.702530');
INSERT INTO events VALUES('evt_3336c5bba0a1','case.message.received','test','desk','desk:c1',NULL,'case_1a66121a61db','{"thread_ref": "tc", "subject": "Help", "body": "Certificate expired", "customer": {"name": "Mia Chen", "email": "mia@example.com"}, "product": "Klasio"}','2026-11-24 08:14:46.750213');
CREATE TABLE incidents (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	severity VARCHAR(8) NOT NULL, 
	signature VARCHAR(300) NOT NULL, 
	summary TEXT NOT NULL, 
	needs_attention BOOLEAN NOT NULL, 
	first_seen DATETIME NOT NULL, 
	last_seen DATETIME NOT NULL, 
	resolved_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE knowledge (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	body TEXT NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	source VARCHAR(500) NOT NULL, 
	product VARCHAR(100), 
	version VARCHAR(50), 
	status VARCHAR(16) NOT NULL, 
	customer_id VARCHAR(40), 
	case_ids JSON NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	review_at DATETIME, 
	product_id VARCHAR(40), 
	visibility VARCHAR(16), 
	derived_from JSON, 
	PRIMARY KEY (id)
);
INSERT INTO knowledge VALUES('kb_cee8f17c634d','test','Exporting quizzes','Quiz export is a Pro plan feature. Upgrade under Settings > Billing.','doc','','Klasio',NULL,'verified',NULL,'[]','seed','2026-11-24 08:14:46.910636','2026-11-24 08:14:46.910651',NULL,NULL,'public','[]');
CREATE TABLE kv (
	namespace VARCHAR(100) NOT NULL, 
	"key" VARCHAR(300) NOT NULL, 
	value JSON NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (namespace, "key")
);
INSERT INTO kv VALUES('stall_alert','case_fd6849eda56e','"2026-12-14"','2026-11-24 08:14:46.904729');
CREATE TABLE outbound (
	id VARCHAR(40) NOT NULL, 
	draft_id VARCHAR(40) NOT NULL, 
	idempotency_key VARCHAR(200) NOT NULL, 
	connector VARCHAR(64), 
	destination VARCHAR(300), 
	status VARCHAR(16) NOT NULL, 
	provider_ref VARCHAR(300), 
	attempts INTEGER NOT NULL, 
	error TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	sent_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (idempotency_key)
);
INSERT INTO outbound VALUES('out_8f79d0b4a43e','drf_825b55c57925','drf_825b55c57925:r1','desk','ta','sent','ref-1',1,'','2026-11-24 08:14:46.666597','2026-11-24 08:14:46.668160');
INSERT INTO outbound VALUES('out_d4d0c79658ea','drf_fc23ba4b054e','drf_fc23ba4b054e:r1','desk','tb','sent','ref-2',1,'','2026-11-24 08:14:46.719206','2026-11-24 08:14:46.720117');
INSERT INTO outbound VALUES('out_818b719bf2be','drf_5154f1ac6ac6','drf_5154f1ac6ac6:r1','desk','tb','sent','ref-3',1,'','2026-11-24 08:14:46.743143','2026-11-24 08:14:46.743795');
INSERT INTO outbound VALUES('out_1ed92bdc9a3c','drf_f50908b39d8b','drf_f50908b39d8b:r1','desk','tc','sent','ref-4',1,'','2026-11-24 08:14:46.759313','2026-11-24 08:14:46.759850');
INSERT INTO outbound VALUES('out_7fea13c4f789','drf_4b1765b44fbb','drf_4b1765b44fbb:r1','desk','tc','sent','ref-5',1,'','2026-11-24 08:14:46.818469','2026-11-24 08:14:46.819679');
INSERT INTO outbound VALUES('out_86780de27fe2','drf_3255e1b229a5','drf_3255e1b229a5:r1','desk','tc','sent','ref-6',1,'','2026-11-24 08:14:46.856691','2026-11-24 08:14:46.859136');
CREATE TABLE scheduled_jobs (
	id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40), 
	kind VARCHAR(32) NOT NULL, 
	due_at DATETIME NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	dedupe_key VARCHAR(200) NOT NULL, 
	payload JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	done_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (dedupe_key)
);
INSERT INTO scheduled_jobs VALUES('job_49631ca00daf','case_1a66121a61db','followup_1','2026-11-25 08:14:46.767757','done','case_1a66121a61db:followup_1:2026-11-24T08:14:46','{"stage": 1}','2026-11-24 08:14:46.771353','2026-11-24 08:14:46.782999');
INSERT INTO scheduled_jobs VALUES('job_93107e1e704f','case_1a66121a61db','followup_2','2026-11-27 08:14:46.767757','done','case_1a66121a61db:followup_2:2026-11-24T08:14:46','{"stage": 2}','2026-11-24 08:14:46.773501','2026-11-24 08:14:46.833520');
INSERT INTO scheduled_jobs VALUES('job_8d252deac0ea','case_1a66121a61db','auto_close','2026-11-26 08:14:46.861913','done','case_1a66121a61db:auto_close:drf_3255e1b229a5','{}','2026-11-24 08:14:46.862121','2026-11-24 08:14:46.869516');
CREATE TABLE schema_migrations (
	id VARCHAR(100) NOT NULL, 
	applied_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
INSERT INTO schema_migrations VALUES('0001_agent_runs_model','2026-11-24 08:14:45.576566');
INSERT INTO schema_migrations VALUES('0002_products','2026-11-24 08:14:45.580443');
INSERT INTO schema_migrations VALUES('0101_team_chat','2026-11-24 08:14:45.589763');
INSERT INTO schema_migrations VALUES('0201_phase2_products','2026-11-24 08:14:45.601642');
INSERT INTO schema_migrations VALUES('0202_phase2_reviews','2026-11-24 08:14:45.605299');
INSERT INTO schema_migrations VALUES('0203_phase2_post_queue','2026-11-24 08:14:45.609271');
INSERT INTO schema_migrations VALUES('0204_phase2_github_links','2026-11-24 08:14:45.612580');
INSERT INTO schema_migrations VALUES('0205_phase2_releases','2026-11-24 08:14:45.618427');
INSERT INTO schema_migrations VALUES('0206_phase2_draft_edits','2026-11-24 08:14:45.624897');
INSERT INTO schema_migrations VALUES('0301_accounts','2026-11-24 08:14:45.637514');
INSERT INTO schema_migrations VALUES('0302_access','2026-11-24 08:14:45.650152');
INSERT INTO schema_migrations VALUES('0303_connectors','2026-11-24 08:14:45.652496');
INSERT INTO schema_migrations VALUES('0304_remote_mcp','2026-11-24 08:14:45.657464');
INSERT INTO schema_migrations VALUES('0305_watched_pages','2026-11-24 08:14:45.663562');
INSERT INTO schema_migrations VALUES('0402_routine_work','2026-11-24 08:14:45.669752');
INSERT INTO schema_migrations VALUES('0404_tech_watch','2026-11-24 08:14:45.673653');
INSERT INTO schema_migrations VALUES('0405_feedback','2026-11-24 08:14:45.685946');
INSERT INTO schema_migrations VALUES('0406_case_flags','2026-11-24 08:14:45.689675');
INSERT INTO schema_migrations VALUES('0409_knowledge_embeddings','2026-11-24 08:14:45.690204');
CREATE TABLE approvals (
	id VARCHAR(40) NOT NULL, 
	draft_id VARCHAR(40) NOT NULL, 
	revision INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	approver VARCHAR(100) NOT NULL, 
	decision VARCHAR(16) NOT NULL, 
	note TEXT NOT NULL, 
	via VARCHAR(32) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_approval_once_per_reviewer UNIQUE (draft_id, approver), 
	FOREIGN KEY(draft_id) REFERENCES drafts (id)
);
INSERT INTO approvals VALUES('apv_0f84a1a81f83','drf_5154f1ac6ac6',1,'358d1499431de5deddd7720a65b1d2c2a31be0973ebd0b56a48973d912a0ab43','lead','approve','','web','2026-11-24 08:14:46.732411','2026-11-26 08:14:46.730788');
INSERT INTO approvals VALUES('apv_aead325ba0b6','drf_4b1765b44fbb',1,'0f78e45a14940241da91e019a285caf559b390a86d76768a78f1b4417d88ffbd','lead','approve','','web','2026-11-24 08:14:46.805217','2026-11-26 08:14:46.804660');
INSERT INTO approvals VALUES('apv_a778f86762b2','drf_3255e1b229a5',1,'3d090dedac4d79d7fd1584646af6195638676a010c107c5a0758cd261e9b0df6','lead','approve','','web','2026-11-24 08:14:46.848330','2026-11-26 08:14:46.847903');
CREATE TABLE cases (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	severity VARCHAR(8) NOT NULL, 
	product VARCHAR(100), 
	product_id VARCHAR(40), 
	category VARCHAR(100), 
	customer_id VARCHAR(40), 
	assignee VARCHAR(64), 
	source VARCHAR(64) NOT NULL, 
	connector VARCHAR(64), 
	thread_ref VARCHAR(300), 
	incident_id VARCHAR(40), 
	summary TEXT NOT NULL, 
	root_cause TEXT NOT NULL, 
	resolution TEXT NOT NULL, 
	needs_attention BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	first_response_at DATETIME, 
	resolved_at DATETIME, 
	closed_at DATETIME, 
	last_inbound_at DATETIME, 
	last_outbound_at DATETIME, 
	last_activity_at DATETIME NOT NULL, 
	meta JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);
INSERT INTO cases VALUES('case_fd6849eda56e','test','customer','Help','new','sev3','Klasio','prd_8fa8e14d925d',NULL,'cus_71cb01eef5f9',NULL,'desk','desk','ta',NULL,'','','',1,'2026-11-24 08:14:46.633658','2026-11-24 08:14:46.699813','2026-11-24 08:14:46.670263',NULL,NULL,'2026-11-24 08:14:46.686000','2026-11-24 08:14:46.670252','2026-11-24 08:14:46.699091','{"destination": null, "related_case": null, "awaiting_approval": true}');
INSERT INTO cases VALUES('case_9beb28b01a00','test','customer','Help','awaiting_customer','sev3','Klasio','prd_8fa8e14d925d',NULL,'cus_bfbdba715943',NULL,'desk','desk','tb',NULL,'','','',1,'2026-11-24 08:14:46.704294','2026-11-24 08:14:46.746174','2026-11-24 08:14:46.721577',NULL,NULL,'2026-11-24 08:14:46.704516','2026-11-24 08:14:46.745399','2026-11-24 08:14:46.745417','{"destination": null, "related_case": null}');
INSERT INTO cases VALUES('case_1a66121a61db','test','customer','Help','closed','sev3','Klasio','prd_8fa8e14d925d',NULL,'cus_a3d6bcec5179',NULL,'desk','desk','tc',NULL,'','Expired certificate','Renewed it',1,'2026-11-24 08:14:46.752836','2026-11-24 08:14:46.865457','2026-11-24 08:14:46.761249','2026-11-24 08:14:46.767757','2026-11-24 08:14:46.864699','2026-11-24 08:14:46.753052','2026-11-24 08:14:46.859908','2026-11-24 08:14:46.859920','{"destination": null, "related_case": null, "verification_evidence": ["https check passes"], "learning_pending": true}');
CREATE TABLE incident_resources (
	id INTEGER NOT NULL, 
	incident_id VARCHAR(40) NOT NULL, 
	resource VARCHAR(300) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	last_message TEXT NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (incident_id, resource), 
	FOREIGN KEY(incident_id) REFERENCES incidents (id)
);
CREATE TABLE messages (
	id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40) NOT NULL, 
	direction VARCHAR(16) NOT NULL, 
	author VARCHAR(200) NOT NULL, 
	body TEXT NOT NULL, 
	connector VARCHAR(64), 
	external_id VARCHAR(300), 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(case_id) REFERENCES cases (id)
);
INSERT INTO messages VALUES('msg_a15886d6e0a6','case_fd6849eda56e','inbound','Priya Raman','Quiz export does nothing','desk',NULL,'2026-11-24 08:14:46.634918');
INSERT INTO messages VALUES('msg_4567989a40ed','case_fd6849eda56e','outbound','athena (policy)',unistr('Hi Priya,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_fd6849eda56e) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'desk','ref-1','2026-11-24 08:14:46.670929');
INSERT INTO messages VALUES('msg_31be5b7f22ae','case_fd6849eda56e','inbound','Priya Raman','Still nothing, and the class is tomorrow','desk',NULL,'2026-11-24 08:14:46.686558');
INSERT INTO messages VALUES('msg_daafcc329cbe','case_9beb28b01a00','inbound','Ravi Kumar','Login page is blank','desk',NULL,'2026-11-24 08:14:46.704766');
INSERT INTO messages VALUES('msg_91f6b939691b','case_9beb28b01a00','outbound','athena (policy)',unistr('Hi Ravi,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_9beb28b01a00) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'desk','ref-2','2026-11-24 08:14:46.722146');
INSERT INTO messages VALUES('msg_5e6c2bec27b4','case_9beb28b01a00','outbound','athena (lead)','Which browser are you using?','desk','ref-3','2026-11-24 08:14:46.746700');
INSERT INTO messages VALUES('msg_38ab38b2d4da','case_1a66121a61db','inbound','Mia Chen','Certificate expired','desk',NULL,'2026-11-24 08:14:46.753281');
INSERT INTO messages VALUES('msg_112f2fc59f0c','case_1a66121a61db','outbound','athena (policy)',unistr('Hi Mia,\u000a\u000aThanks for reaching out. We''ve received your request (reference case_1a66121a61db) and are looking into it now. We''ll follow up as soon as we have something useful to share.\u000a\u000a— Support Team'),'desk','ref-4','2026-11-24 08:14:46.761856');
INSERT INTO messages VALUES('msg_4321004aa3d3','case_1a66121a61db','outbound','athena (lead)',unistr('Hi Mia,\u000a\u000aJust checking in on "Help" (case_1a66121a61db). Is everything still working as expected since our fix? If anything has come back or something new has come up, reply here and we''ll pick it up right away.\u000a\u000a— Support Team'),'desk','ref-5','2026-11-24 08:14:46.821461');
INSERT INTO messages VALUES('msg_27b8bcb0d3ca','case_1a66121a61db','outbound','athena (lead)',unistr('Hi Mia,\u000a\u000aA final check on "Help" (case_1a66121a61db). If everything is still working, there''s nothing you need to do and we''ll close this out. If you need anything else, just reply to this message.\u000a\u000a— Support Team'),'desk','ref-6','2026-11-24 08:14:46.860452');
CREATE TABLE products (
	id VARCHAR(40) NOT NULL, 
	slug VARCHAR(100) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	settings JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	description TEXT, 
	signature TEXT, 
	tone TEXT, 
	categories JSON, 
	style_profile JSON, 
	brief TEXT, 
	brief_meta JSON, 
	onboarded_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (slug)
);
INSERT INTO products VALUES('prd_8fa8e14d925d','klasio','Klasio','{}','2026-11-24 08:14:46.529766','','','','[]','{}','','{}',NULL);
CREATE TABLE team_members (
	id VARCHAR(40) NOT NULL, 
	principal_id VARCHAR(100), 
	surface VARCHAR(16) NOT NULL, 
	connector VARCHAR(64) NOT NULL, 
	chat_user_id VARCHAR(100) NOT NULL, 
	dm_channel VARCHAR(100) NOT NULL, 
	timezone VARCHAR(64) NOT NULL, 
	work_days JSON NOT NULL, 
	work_start VARCHAR(5) NOT NULL, 
	work_end VARCHAR(5) NOT NULL, 
	briefing_time VARCHAR(5) NOT NULL, 
	notify_level VARCHAR(16) NOT NULL, 
	paused_until DATETIME, 
	opted_in_at DATETIME, 
	setup JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_team_member_chat_user UNIQUE (surface, chat_user_id)
);
CREATE TABLE quest_log (
	id VARCHAR(40) NOT NULL, 
	principal_id VARCHAR(100) NOT NULL, 
	day VARCHAR(10) NOT NULL, 
	quest_key VARCHAR(200) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	ref VARCHAR(100), 
	points INTEGER NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	done_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_quest_once_per_day UNIQUE (principal_id, day, quest_key)
);
CREATE TABLE product_sources (
	id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	url VARCHAR(1000), 
	mcp_server VARCHAR(100), 
	trust VARCHAR(16) NOT NULL, 
	schedule VARCHAR(16) NOT NULL, 
	settings JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	last_synced_at DATETIME, 
	last_error TEXT NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE source_pages (
	id INTEGER NOT NULL, 
	source_id VARCHAR(40) NOT NULL, 
	url VARCHAR(1000) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	knowledge_id VARCHAR(40), 
	status VARCHAR(16) NOT NULL, 
	first_seen DATETIME NOT NULL, 
	last_seen DATETIME NOT NULL, 
	changed_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_source_page_url UNIQUE (source_id, url)
);
CREATE TABLE product_proposals (
	id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	settings JSON NOT NULL, 
	draft_id VARCHAR(40), 
	note TEXT NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	decided_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE knowledge_reviews (
	id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40), 
	knowledge_id VARCHAR(40) NOT NULL, 
	reason VARCHAR(32) NOT NULL, 
	page_url VARCHAR(1000) NOT NULL, 
	assignee VARCHAR(100), 
	status VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	closed_at DATETIME, 
	outcome VARCHAR(16), 
	PRIMARY KEY (id)
);
CREATE TABLE post_queue (
	id VARCHAR(40) NOT NULL, 
	draft_id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40), 
	connector VARCHAR(64) NOT NULL, 
	site VARCHAR(32) NOT NULL, 
	"where" VARCHAR(1000) NOT NULL, 
	body TEXT NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	posted_by VARCHAR(100), 
	created_at DATETIME NOT NULL, 
	posted_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (draft_id)
);
CREATE TABLE github_links (
	principal_id VARCHAR(100) NOT NULL, 
	login VARCHAR(100) NOT NULL, 
	token TEXT NOT NULL, 
	method VARCHAR(16) NOT NULL, 
	scopes VARCHAR(300) NOT NULL, 
	linked_at DATETIME NOT NULL, 
	last_used_at DATETIME, 
	PRIMARY KEY (principal_id)
);
CREATE TABLE releases (
	id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40), 
	repo VARCHAR(200) NOT NULL, 
	tag VARCHAR(100) NOT NULL, 
	name VARCHAR(300) NOT NULL, 
	url VARCHAR(500) NOT NULL, 
	notes TEXT NOT NULL, 
	case_id VARCHAR(40), 
	status VARCHAR(16) NOT NULL, 
	matched JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	deployed_at DATETIME, 
	deployed_by VARCHAR(100), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_release_repo_tag UNIQUE (repo, tag)
);
CREATE TABLE release_checklists (
	id INTEGER NOT NULL, 
	release_id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40), 
	"key" VARCHAR(40) NOT NULL, 
	label VARCHAR(200) NOT NULL, 
	automatic BOOLEAN NOT NULL, 
	done BOOLEAN NOT NULL, 
	done_by VARCHAR(100), 
	done_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_release_checklist_item UNIQUE (release_id, "key")
);
CREATE TABLE draft_edits (
	id VARCHAR(40) NOT NULL, 
	draft_id VARCHAR(40) NOT NULL, 
	original_draft_id VARCHAR(40) NOT NULL, 
	case_id VARCHAR(40), 
	product_id VARCHAR(40), 
	kind VARCHAR(32) NOT NULL, 
	editor VARCHAR(100) NOT NULL, 
	original TEXT NOT NULL, 
	final TEXT NOT NULL, 
	tags JSON NOT NULL, 
	similarity FLOAT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (draft_id)
);
CREATE TABLE users (
	id VARCHAR(100) NOT NULL, 
	email VARCHAR(320), 
	name VARCHAR(200) NOT NULL, 
	role VARCHAR(32) NOT NULL, 
	max_level INTEGER NOT NULL, 
	password_hash VARCHAR(300), 
	must_change_password BOOLEAN NOT NULL, 
	password_changed_at DATETIME, 
	slack_user_id VARCHAR(100), 
	mattermost_user_id VARCHAR(100), 
	telegram_id VARCHAR(32), 
	github_login VARCHAR(100), 
	totp_secret TEXT, 
	totp_enabled BOOLEAN NOT NULL, 
	totp_last_step INTEGER NOT NULL, 
	disabled BOOLEAN NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	last_login_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (email)
);
INSERT INTO users VALUES('lead',NULL,'','lead',4,NULL,1,NULL,NULL,NULL,'111',NULL,NULL,0,0,0,'athena.yaml','athena.yaml','2026-11-24 08:14:45.703941','2026-11-24 08:14:45.703951',NULL);
INSERT INTO users VALUES('agent',NULL,'','support_engineer',3,NULL,1,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'athena.yaml','athena.yaml','2026-11-24 08:14:45.704058','2026-11-24 08:14:45.704065',NULL);
INSERT INTO users VALUES('junior',NULL,'','support_engineer',2,NULL,1,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'athena.yaml','athena.yaml','2026-11-24 08:14:45.704067','2026-11-24 08:14:45.704068',NULL);
INSERT INTO users VALUES('cto',NULL,'','admin',5,NULL,1,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'athena.yaml','athena.yaml','2026-11-24 08:14:45.704070','2026-11-24 08:14:45.704071',NULL);
INSERT INTO users VALUES('sec',NULL,'','admin',5,NULL,1,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'athena.yaml','athena.yaml','2026-11-24 08:14:45.704073','2026-11-24 08:14:45.704074',NULL);
INSERT INTO users VALUES('ada','ada@example.com','Ada','admin',5,'$argon2id$v=19$m=8,t=1,p=1$cO3XQyo6cH5O+l890fDUEg$gFXN19ZIgF33UoY7lGVknWpFErIKvlE/28IolFAM3to',0,'2026-11-24 08:14:46.585770',NULL,NULL,NULL,NULL,NULL,0,0,0,'console','seed','2026-11-24 08:14:46.579782','2026-11-24 08:14:46.586391',NULL);
INSERT INTO users VALUES('sue','sue@example.com','Sue','support_engineer',3,'$argon2id$v=19$m=8,t=1,p=1$PDj1qUfFijYtDVE1U6wjPQ$cW1/sRndiYA6Mlzu4T9PbmeVgl0eIghkyybHdl7lGJ4',0,'2026-11-24 08:14:46.599089',NULL,NULL,NULL,NULL,NULL,0,0,0,'console','seed','2026-11-24 08:14:46.592501','2026-11-24 08:14:46.599255',NULL);
INSERT INTO users VALUES('eli','eli@example.com','Eli','engineer',0,'$argon2id$v=19$m=8,t=1,p=1$Wc1H84tA8jcndfHrLCtk6g$D+2SY7k+vgzvY5X2lcm0BE3rNzWIn0e4TfeWSygOdIk',0,'2026-11-24 08:14:46.604165',NULL,NULL,NULL,NULL,NULL,0,0,0,'console','seed','2026-11-24 08:14:46.602281','2026-11-24 08:14:46.604288',NULL);
INSERT INTO users VALUES('ops','ops@example.com','Ops','operator',0,'$argon2id$v=19$m=8,t=1,p=1$glcMExzkiltdDbzq3F15lQ$h247dBucZIcvn3L22WohF5G77t70dCTmMsMM+faOjI8',0,'2026-11-24 08:14:46.614729',NULL,NULL,NULL,NULL,NULL,0,0,0,'console','seed','2026-11-24 08:14:46.611648','2026-11-24 08:14:46.614995',NULL);
CREATE TABLE user_sessions (
	id VARCHAR(64) NOT NULL, 
	user_id VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	ip VARCHAR(64) NOT NULL, 
	user_agent VARCHAR(300) NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE login_events (
	id INTEGER NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	user_id VARCHAR(100), 
	ip VARCHAR(64) NOT NULL, 
	user_agent VARCHAR(300) NOT NULL, 
	success BOOLEAN NOT NULL, 
	reason VARCHAR(32) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE teams (
	id VARCHAR(40) NOT NULL, 
	slug VARCHAR(100) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (slug)
);
CREATE TABLE team_users (
	team_id VARCHAR(40) NOT NULL, 
	user_id VARCHAR(100) NOT NULL, 
	added_at DATETIME NOT NULL, 
	PRIMARY KEY (team_id, user_id)
);
CREATE TABLE team_products (
	team_id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	added_at DATETIME NOT NULL, 
	PRIMARY KEY (team_id, product_id)
);
CREATE TABLE product_levels (
	id INTEGER NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	subject VARCHAR(160) NOT NULL, 
	max_level INTEGER NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_product_level_subject UNIQUE (product_id, subject)
);
CREATE TABLE connectors (
	id VARCHAR(40) NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	type VARCHAR(64) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	settings JSON NOT NULL, 
	secrets TEXT, 
	owner_user_id VARCHAR(100), 
	shared_with_team_id VARCHAR(40), 
	product_id VARCHAR(40), 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
);
CREATE TABLE oauth_clients (
	client_id VARCHAR(100) NOT NULL, 
	info JSON NOT NULL, 
	secret TEXT, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (client_id)
);
CREATE TABLE oauth_requests (
	id VARCHAR(64) NOT NULL, 
	client_id VARCHAR(100) NOT NULL, 
	params JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used BOOLEAN NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE oauth_codes (
	code_hash VARCHAR(64) NOT NULL, 
	client_id VARCHAR(100) NOT NULL, 
	user_id VARCHAR(100) NOT NULL, 
	grant_id VARCHAR(40) NOT NULL, 
	params JSON NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
	PRIMARY KEY (code_hash)
);
CREATE TABLE oauth_tokens (
	token_hash VARCHAR(64) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	client_id VARCHAR(100) NOT NULL, 
	user_id VARCHAR(100) NOT NULL, 
	grant_id VARCHAR(40) NOT NULL, 
	scopes JSON NOT NULL, 
	resource VARCHAR(500), 
	expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (token_hash)
);
CREATE TABLE watched_pages (
	id VARCHAR(40) NOT NULL, 
	url VARCHAR(1000) NOT NULL, 
	label VARCHAR(200) NOT NULL, 
	product_id VARCHAR(40), 
	connector VARCHAR(64) NOT NULL, 
	every_minutes INTEGER NOT NULL, 
	css VARCHAR(300) NOT NULL, 
	region_regex VARCHAR(500) NOT NULL, 
	ignore_regex VARCHAR(500) NOT NULL, 
	min_changed_chars INTEGER NOT NULL, 
	render_js BOOLEAN NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_checked_at DATETIME, 
	last_changed_at DATETIME, 
	last_error TEXT NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (url)
);
CREATE TABLE n8n_tools (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	name VARCHAR(60) NOT NULL, 
	description TEXT NOT NULL, 
	input_schema JSON NOT NULL, 
	url VARCHAR(500) NOT NULL, 
	level INTEGER NOT NULL, 
	changes_customer_data BOOLEAN NOT NULL, 
	product_id VARCHAR(40), 
	auth_header VARCHAR(100), 
	secret_env VARCHAR(100), 
	timeout_seconds DOUBLE NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
);
CREATE TABLE product_action_levels (
	id VARCHAR(40) NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	action VARCHAR(120) NOT NULL, 
	level INTEGER NOT NULL, 
	note TEXT NOT NULL, 
	updated_by VARCHAR(100) NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_product_action_level UNIQUE (product_id, action)
);
CREATE TABLE vuln_items (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	product_id VARCHAR(40) NOT NULL, 
	advisory_id VARCHAR(120) NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	source_ids JSON NOT NULL, 
	ecosystem VARCHAR(32) NOT NULL, 
	package VARCHAR(300) NOT NULL, 
	version VARCHAR(100), 
	affected_range TEXT NOT NULL, 
	fixed_version VARCHAR(100), 
	affected JSON NOT NULL, 
	severity VARCHAR(16) NOT NULL, 
	title VARCHAR(500) NOT NULL, 
	url VARCHAR(500) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	reason TEXT NOT NULL, 
	case_id VARCHAR(40), 
	published_at VARCHAR(40), 
	first_seen_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_vuln_item UNIQUE (product_id, advisory_id, ecosystem, package)
);
CREATE TABLE csat_responses (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	case_id VARCHAR(40) NOT NULL, 
	customer_id VARCHAR(40), 
	product_id VARCHAR(40), 
	token VARCHAR(64) NOT NULL, 
	draft_id VARCHAR(40), 
	sent_at DATETIME NOT NULL, 
	score INTEGER, 
	comment TEXT NOT NULL, 
	answered_via VARCHAR(16), 
	answered_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (case_id), 
	UNIQUE (token)
);
CREATE TABLE review_invites (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	case_id VARCHAR(40) NOT NULL, 
	customer_id VARCHAR(40), 
	product_id VARCHAR(40), 
	status VARCHAR(16) NOT NULL, 
	reason TEXT NOT NULL, 
	draft_id VARCHAR(40), 
	token VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	sent_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (case_id), 
	UNIQUE (token)
);
CREATE TABLE case_flags (
	id VARCHAR(40) NOT NULL, 
	org_id VARCHAR(64) NOT NULL, 
	case_id VARCHAR(40) NOT NULL, 
	customer_id VARCHAR(40), 
	type VARCHAR(16) NOT NULL, 
	reason TEXT NOT NULL, 
	evidence JSON NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	created_by VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	routed_to VARCHAR(100), 
	cleared_at DATETIME, 
	cleared_by VARCHAR(100), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_case_flag_type UNIQUE (case_id, type)
);
PRAGMA writable_schema=ON;
INSERT INTO sqlite_schema(type,name,tbl_name,rootpage,sql)VALUES('table','knowledge_fts','knowledge_fts',0,'CREATE VIRTUAL TABLE knowledge_fts USING fts5(kid UNINDEXED, title, body, tokenize=''porter unicode61'')');
CREATE TABLE IF NOT EXISTS 'knowledge_fts_data'(id INTEGER PRIMARY KEY, block BLOB);
INSERT INTO knowledge_fts_data VALUES(1,x'0100020b');
INSERT INTO knowledge_fts_data VALUES(10,x'000000000101010001010101');
INSERT INTO knowledge_fts_data VALUES(137438953473,x'000000860230610106010205010462696c6c010601020c01066578706f7274010c010102010203010666656174757201060102080102697301060102040104706c616e01060102070202726f010601020601047175697a010601020205017a01060101030103736574010601020b0105756e646572010601020a02057067726164010601020904080b100d090b090b080a0c');
CREATE TABLE IF NOT EXISTS 'knowledge_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID;
INSERT INTO knowledge_fts_idx VALUES(1,x'',2);
CREATE TABLE IF NOT EXISTS 'knowledge_fts_content'(id INTEGER PRIMARY KEY, c0, c1, c2);
INSERT INTO knowledge_fts_content VALUES(1,'kb_cee8f17c634d','Exporting quizzes','Quiz export is a Pro plan feature. Upgrade under Settings > Billing.');
CREATE TABLE IF NOT EXISTS 'knowledge_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB);
INSERT INTO knowledge_fts_docsize VALUES(1,x'00020b');
CREATE TABLE IF NOT EXISTS 'knowledge_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID;
INSERT INTO knowledge_fts_config VALUES('version',4);
CREATE INDEX ix_agent_runs_case_id ON agent_runs (case_id);
CREATE INDEX ix_audit_events_case_id ON audit_events (case_id);
CREATE INDEX ix_customers_org_id ON customers (org_id);
CREATE INDEX ix_customers_email ON customers (email);
CREATE INDEX ix_dev_issues_case_id ON dev_issues (case_id);
CREATE INDEX ix_drafts_thread_key ON drafts (thread_key);
CREATE INDEX ix_drafts_status ON drafts (status);
CREATE INDEX ix_drafts_case_id ON drafts (case_id);
CREATE INDEX ix_events_event_type ON events (event_type);
CREATE INDEX ix_incidents_signature ON incidents (signature);
CREATE INDEX ix_incidents_status ON incidents (status);
CREATE INDEX ix_knowledge_product_id ON knowledge (product_id);
CREATE INDEX ix_knowledge_status ON knowledge (status);
CREATE INDEX ix_knowledge_customer_id ON knowledge (customer_id);
CREATE INDEX ix_knowledge_org_id ON knowledge (org_id);
CREATE INDEX ix_outbound_draft_id ON outbound (draft_id);
CREATE INDEX ix_scheduled_jobs_status ON scheduled_jobs (status);
CREATE INDEX ix_scheduled_jobs_case_id ON scheduled_jobs (case_id);
CREATE INDEX ix_scheduled_jobs_due_at ON scheduled_jobs (due_at);
CREATE INDEX ix_approvals_draft_id ON approvals (draft_id);
CREATE INDEX ix_cases_incident_id ON cases (incident_id);
CREATE INDEX ix_cases_org_id ON cases (org_id);
CREATE INDEX ix_cases_thread_ref ON cases (thread_ref);
CREATE INDEX ix_cases_status ON cases (status);
CREATE INDEX ix_cases_needs_attention ON cases (needs_attention);
CREATE INDEX ix_cases_product_id ON cases (product_id);
CREATE INDEX ix_incident_resources_incident_id ON incident_resources (incident_id);
CREATE INDEX ix_messages_case_id ON messages (case_id);
CREATE INDEX ix_team_members_principal_id ON team_members (principal_id);
CREATE INDEX ix_quest_log_day ON quest_log (day);
CREATE INDEX ix_quest_log_principal_id ON quest_log (principal_id);
CREATE INDEX ix_product_sources_product_id ON product_sources (product_id);
CREATE INDEX ix_source_pages_source_id ON source_pages (source_id);
CREATE INDEX ix_source_pages_knowledge_id ON source_pages (knowledge_id);
CREATE INDEX ix_product_proposals_product_id ON product_proposals (product_id);
CREATE INDEX ix_product_proposals_status ON product_proposals (status);
CREATE INDEX ix_knowledge_reviews_status ON knowledge_reviews (status);
CREATE INDEX ix_knowledge_reviews_knowledge_id ON knowledge_reviews (knowledge_id);
CREATE INDEX ix_knowledge_reviews_product_id ON knowledge_reviews (product_id);
CREATE INDEX ix_knowledge_reviews_assignee ON knowledge_reviews (assignee);
CREATE INDEX ix_post_queue_status ON post_queue (status);
CREATE INDEX ix_post_queue_case_id ON post_queue (case_id);
CREATE INDEX ix_releases_product_id ON releases (product_id);
CREATE INDEX ix_releases_status ON releases (status);
CREATE INDEX ix_release_checklists_release_id ON release_checklists (release_id);
CREATE INDEX ix_release_checklists_done ON release_checklists (done);
CREATE INDEX ix_release_checklists_product_id ON release_checklists (product_id);
CREATE INDEX ix_draft_edits_created_at ON draft_edits (created_at);
CREATE INDEX ix_draft_edits_case_id ON draft_edits (case_id);
CREATE INDEX ix_draft_edits_product_id ON draft_edits (product_id);
CREATE INDEX ix_users_slack_user_id ON users (slack_user_id);
CREATE INDEX ix_users_mattermost_user_id ON users (mattermost_user_id);
CREATE INDEX ix_users_telegram_id ON users (telegram_id);
CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id);
CREATE INDEX ix_login_events_user_id ON login_events (user_id);
CREATE INDEX ix_login_events_created_at ON login_events (created_at);
CREATE INDEX ix_login_events_ip ON login_events (ip);
CREATE INDEX ix_login_events_email ON login_events (email);
CREATE INDEX ix_team_users_user_id ON team_users (user_id);
CREATE INDEX ix_team_products_product_id ON team_products (product_id);
CREATE INDEX ix_product_levels_product_id ON product_levels (product_id);
CREATE INDEX ix_connectors_owner_user_id ON connectors (owner_user_id);
CREATE INDEX ix_oauth_codes_client_id ON oauth_codes (client_id);
CREATE INDEX ix_oauth_codes_grant_id ON oauth_codes (grant_id);
CREATE INDEX ix_oauth_tokens_user_id ON oauth_tokens (user_id);
CREATE INDEX ix_oauth_tokens_client_id ON oauth_tokens (client_id);
CREATE INDEX ix_oauth_tokens_grant_id ON oauth_tokens (grant_id);
CREATE INDEX ix_watched_pages_product_id ON watched_pages (product_id);
CREATE INDEX ix_n8n_tools_product_id ON n8n_tools (product_id);
CREATE INDEX ix_n8n_tools_org_id ON n8n_tools (org_id);
CREATE INDEX ix_product_action_levels_product_id ON product_action_levels (product_id);
CREATE INDEX ix_vuln_items_status ON vuln_items (status);
CREATE INDEX ix_vuln_items_org_id ON vuln_items (org_id);
CREATE INDEX ix_vuln_items_product_id ON vuln_items (product_id);
CREATE INDEX ix_vuln_items_advisory_id ON vuln_items (advisory_id);
CREATE INDEX ix_vuln_items_case_id ON vuln_items (case_id);
CREATE INDEX ix_vuln_items_first_seen_at ON vuln_items (first_seen_at);
CREATE INDEX ix_csat_responses_customer_id ON csat_responses (customer_id);
CREATE INDEX ix_csat_responses_sent_at ON csat_responses (sent_at);
CREATE INDEX ix_csat_responses_product_id ON csat_responses (product_id);
CREATE INDEX ix_csat_responses_org_id ON csat_responses (org_id);
CREATE INDEX ix_csat_responses_answered_at ON csat_responses (answered_at);
CREATE INDEX ix_review_invites_sent_at ON review_invites (sent_at);
CREATE INDEX ix_review_invites_status ON review_invites (status);
CREATE INDEX ix_review_invites_org_id ON review_invites (org_id);
CREATE INDEX ix_review_invites_product_id ON review_invites (product_id);
CREATE INDEX ix_review_invites_customer_id ON review_invites (customer_id);
CREATE INDEX ix_case_flags_customer_id ON case_flags (customer_id);
CREATE INDEX ix_case_flags_org_id ON case_flags (org_id);
CREATE INDEX ix_case_flags_case_id ON case_flags (case_id);
PRAGMA writable_schema=OFF;
COMMIT;
