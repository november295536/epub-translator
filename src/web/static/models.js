// Choosing a provider, one of its models and the reasoning effort: the state
// behind the three selects of _model_choice.html.

// `providers` as in the API ([{name, label, default_model, models}]);
// `current` {backend, model, effort}, `backend` being the provider's name.
// `images`: only models that take images will do; `preferred` {model, effort}:
// what a change of the provider picks, when it has it; `onPick` is told what
// the user changed.
function modelChoice(providers, current, { images = false, preferred = {}, onPick = () => {} } = {}) {
    return {
        providers: providers.map(p => {
            const models = p.models.filter(m => m.images || !images);
            return { ...p, models, reason: models.length ? '' : '目前不支援圖片' };
        }),
        ...current,

        provider() { return this.providers.find(p => p.name === this.backend); },
        // undefined for a stored model the provider no longer lists
        info() { return this.provider().models.find(m => m.alias === this.model); },
        efforts() { return this.info() ? this.info().efforts : []; },

        // The provider's models by family (the first word of the label)
        groups() {
            const groups = [];
            for (const m of this.provider().models) {
                const label = m.alias.includes('-') ? m.label.split(/[ -]/)[0] : this.provider().label;
                let group = groups.find(g => g.label === label);
                if (!group) groups.push(group = { label, models: [] });
                group.models.push(m);
            }
            return groups;
        },

        pickProvider(name) {
            this.backend = name;
            const { models, default_model, page_model } = this.provider();
            const other = images ? page_model : default_model;  // page_model: as role_default (src/pdf/settings.py)
            this.pickModel(models.some(m => m.alias === preferred.model) ? preferred.model : other);
        },
        pickModel(alias) {
            this.model = alias;
            const efforts = this.efforts();
            const effort = preferred.effort || 'low';  // as the server: the level is kept while the model takes it
            if (!efforts.includes(this.effort)) this.effort = efforts.includes(effort) ? effort : efforts[0] || null;
            onPick({ backend: this.backend, model: alias });
        },
        pickEffort(level) {
            this.effort = level;
            onPick({ effort: level });
        },

        text() {
            const info = this.info();
            return [this.provider().label, info ? info.label : this.model, this.effort].filter(Boolean).join('，');
        },
        // for the `translation` of a request; null: a model that is not offered
        value() {
            return this.info() ? { backend: this.backend, model: this.model, effort: this.effort } : null;
        },
    };
}

// The choices for the two roles of a PDF page, {rebuild, check}, from
// conversion settings (rebuild_provider, rebuild_model, ...)
function pageModels(providers, settings, defaults) {
    const role = (from, name) => ({ backend: from[name + '_provider'], model: from[name + '_model'], effort: from[name + '_effort'] });
    return Object.fromEntries(['rebuild', 'check'].map(name =>
        [name, modelChoice(providers, role(settings, name), { images: true, preferred: role(defaults, name) })]));
}

// ... and back
function pageSettings(roles) {
    return Object.fromEntries(Object.entries(roles).flatMap(([name, choice]) => [
        [name + '_provider', choice.backend], [name + '_model', choice.model], [name + '_effort', choice.effort]]));
}
