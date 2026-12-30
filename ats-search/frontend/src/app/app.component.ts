import { Component } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { HttpClient } from '@angular/common/http';
import { Subject, debounceTime } from 'rxjs';

interface SearchHit {
  type: 'candidate' | 'job';
  index: string;
  id: string;
  score: number | null;
  source: Record<string, unknown>;
  highlight: Record<string, string[]>;
}
interface SearchResponse { total: number; took_ms: number; results: SearchHit[]; }

@Component({
  selector: 'app-root',
  standalone: true,
  imports: [CommonModule, FormsModule],
  template: `
  <div class="wrap">
    <h1>ATS Search</h1>
    <form (ngSubmit)="search()" class="bar">
      <input name="q" [(ngModel)]="query" (ngModelChange)="typing$.next($event)"
             placeholder="Type any word… (candidates and jobs)" autofocus>
      <button type="submit">Search</button>
    </form>

    <div class="meta" *ngIf="loading">Searching…</div>
    <div class="meta error" *ngIf="error">{{ error }}</div>
    <div class="meta" *ngIf="data && !loading">
      {{ data.total }} result(s) in {{ data.took_ms }} ms
    </div>

    <div class="layout">
      <div class="list">
        <div class="card" *ngFor="let h of data?.results" (click)="open(h)"
             [class.active]="selected?.id === h.id && selected?.type === h.type">
          <span class="tag" [class.job]="h.type === 'job'">{{ h.type }}</span>
          <strong>{{ title(h) }}</strong>
          <div class="hl" *ngFor="let f of highlightKeys(h)">
            <em>{{ f }}:</em> <span [innerHTML]="h.highlight[f][0]"></span>
          </div>
        </div>
      </div>

      <div class="detail" *ngIf="selected">
        <h3>{{ selected.type | titlecase }} details (from PostgreSQL)</h3>
        <div *ngIf="detailLoading">Loading…</div>
        <div *ngIf="detailError" class="error">{{ detailError }}</div>
        <dl *ngIf="detail">
          <ng-container *ngFor="let k of keys(detail)">
            <dt>{{ k }}</dt><dd>{{ detail[k] }}</dd>
          </ng-container>
        </dl>
      </div>
    </div>
  </div>
  `,
  styles: [`
    .wrap{max-width:1100px;margin:2rem auto;padding:0 1rem}
    .bar{display:flex;gap:.5rem}
    input{flex:1;padding:.75rem;font-size:1rem;border:1px solid #bbb;border-radius:6px}
    button{padding:.75rem 1.5rem;font-size:1rem;border:0;border-radius:6px;background:#1a56db;color:#fff;cursor:pointer}
    .meta{margin:1rem 0;color:#666} .error{color:#b00020}
    .layout{display:flex;gap:1rem;align-items:flex-start}
    .list{flex:1}
    .card{background:#fff;border:1px solid #ddd;border-radius:8px;padding:.7rem 1rem;margin-bottom:.7rem;cursor:pointer}
    .card:hover,.card.active{border-color:#1a56db}
    .tag{font-size:.7rem;background:#e0e9ff;color:#1a56db;padding:.1rem .5rem;border-radius:10px;margin-right:.5rem;text-transform:uppercase}
    .tag.job{background:#dcfce7;color:#15803d}
    .hl{font-size:.85rem;color:#555;margin-top:.3rem}
    :host ::ng-deep mark{background:#fde68a}
    .detail{flex:1;background:#fff;border:1px solid #ddd;border-radius:8px;padding:1rem;position:sticky;top:1rem}
    dl{display:grid;grid-template-columns:max-content 1fr;gap:.3rem 1rem;margin:0}
    dt{font-weight:600;color:#555} dd{margin:0;word-break:break-word}
  `],
})
export class AppComponent {
  query = '';
  data: SearchResponse | null = null;
  loading = false;
  error = '';
  selected: SearchHit | null = null;
  detail: Record<string, unknown> | null = null;
  detailLoading = false;
  detailError = '';
  typing$ = new Subject<string>();

  constructor(private http: HttpClient) {
    // live search while typing (remove these 3 lines if you only want the Search button)
    this.typing$.pipe(debounceTime(400)).subscribe(() => this.search());
  }

  search() {
    this.loading = true; this.error = ''; this.selected = null; this.detail = null;
    this.http.get<SearchResponse>('/api/quick-search', { params: { q: this.query } }).subscribe({
      next: d => { this.data = d; this.loading = false; },
      error: e => { this.error = e.error?.detail ?? e.message; this.loading = false; },
    });
  }

  open(h: SearchHit) {
    this.selected = h; this.detail = null; this.detailError = ''; this.detailLoading = true;
    const path = h.type === 'candidate' ? 'candidates' : 'jobs';
    this.http.get<Record<string, unknown>>(`/api/${path}/${encodeURIComponent(h.id)}`).subscribe({
      next: d => { this.detail = d; this.detailLoading = false; },
      error: e => { this.detailError = e.error?.detail ?? e.message; this.detailLoading = false; },
    });
  }

  title(h: SearchHit): string {
    const s = h.source;
    const pick = ['full_name', 'name', 'candidate_name', 'job_title', 'title', 'position']
      .map(k => s[k]).find(v => typeof v === 'string' && v);
    return (pick as string) ?? `${h.type} ${h.id}`;
  }

  highlightKeys(h: SearchHit): string[] { return Object.keys(h.highlight ?? {}).slice(0, 3); }
  keys(o: object): string[] { return Object.keys(o); }
}
