// Choosing a model and its reasoning effort in a select (the pages that
// have no project settings to read them from).

// The models ({backend, alias, ...}) in groups of backend and family (the
// alias up to its first '-'), in list order
function groupModels(models) {
    const groups = [];
    for (const m of models) {
        const dash = m.alias.indexOf('-');
        const label = dash > 0 ? m.backend + '：' + m.alias.slice(0, dash) : m.backend;
        let group = groups.find(g => g.label === label);
        if (!group) groups.push(group = { label, models: [] });
        group.models.push(m);
    }
    return groups;
}

// The effort to use after a change of the model: the same one when the
// model takes it, else its lowest level; null when it takes none
function effortFor(model, effort) {
    const efforts = model ? model.efforts : [];
    return efforts.includes(effort) ? effort : (efforts[0] || null);
}

// The model the translation will use: `backends` as in GET .../model,
// `current` {backend, model, effort}
function translationChoice(backends, current) {
    return {
        models: backends.flatMap(b => b.models.map(m => ({ ...m, backend: b.name, key: b.name + '/' + m.alias }))),
        key: current.backend + '/' + current.model,
        effort: current.effort,

        groups() { return groupModels(this.models); },
        model() { return this.models.find(m => m.key === this.key); },
        efforts() { return this.model() ? this.model().efforts : []; },
        pick(key) {
            this.key = key;
            this.effort = effortFor(this.model(), this.effort);
        },
        // for the `translation` of a request
        value() {
            const model = this.model();
            return model ? { backend: model.backend, model: model.alias, effort: this.effort } : null;
        },
    };
}

// The models that rebuild and check the pages of a PDF: `models` as in GET
// /api/conversion/models, `current` the settings with rebuild_model, ...
function pageModels(models, { rebuild_model, rebuild_effort, check_model, check_effort }) {
    return {
        models: models.map(m => ({ ...m, backend: 'copilot-sdk' })),
        settings: { rebuild_model, rebuild_effort, check_model, check_effort },

        model(role) { return this.models.find(m => m.alias === this.settings[role + '_model']); },
        efforts(role) { return this.model(role) ? this.model(role).efforts : []; },
        pick(role, alias) {
            this.settings[role + '_model'] = alias;
            this.settings[role + '_effort'] = effortFor(this.model(role), this.settings[role + '_effort']);
        },
        // whether anything differs from the settings `other`
        changed(other) { return Object.keys(this.settings).some(key => this.settings[key] !== other[key]); },
    };
}
