using PhyloNetworks
using SNaQ
using Random
using Distributed
using CSV

function require_file(path::String, label::String)
    isfile(path) || error("$(label) not found: $(path)")
end

function network_score(network)
    if hasproperty(network, :fscore)
        return Float64(getproperty(network, :fscore))
    elseif hasproperty(network, :loglik)
        return Float64(getproperty(network, :loglik))
    end
    error("The inferred network exposes neither fscore nor loglik")
end

function calculate_cf(gene_tree_path::String, output_path::String, mapping::String="")
    require_file(gene_tree_path, "Gene-tree collection")
    mkpath(dirname(abspath(output_path)))
    if isempty(mapping)
        SNaQ.readtrees2CF(gene_tree_path; CFfile=output_path, writeTab=true, writeSummary=false)
    else
        taxon_map = Dict{String,String}()
        for group in split(mapping, ';'; keepempty=false)
            species, alleles = split(strip(group), ':'; limit=2)
            for allele in split(alleles, ',')
                taxon_map[strip(allele)] = strip(species)
            end
        end
        quartets, labels = countquartetsintrees(readMultiTopology(gene_tree_path), taxon_map)
        CSV.write(output_path, tablequartetCF(quartets, labels))
    end
    require_file(output_path, "Quartet concordance-factor table")
    filesize(output_path) > 0 || error("Empty quartet concordance-factor table: $(output_path)")
end

function run_network(cf_path::String, species_tree_path::String, output_dir::String,
                     cpu_processes::Int, h::Int, n_runs::Int, seed::Int)
    require_file(cf_path, "Quartet concordance-factor table")
    require_file(species_tree_path, "Starting species tree")
    n_runs > 0 || error("runs must be positive")
    cpu_processes > 0 || error("CPU process count must be positive")
    h >= 0 || error("hmax must be nonnegative")
    seed > 0 || error("seed must be positive")
    mkpath(output_dir)
    requested_workers = min(max(cpu_processes - 1, 0), max(n_runs - 1, 0))
    added_workers = requested_workers > 0 ? addprocs(requested_workers) : Int[]
    if !isempty(added_workers)
        Distributed.remotecall_eval(Main, added_workers, :(using PhyloNetworks, SNaQ))
    end
    cf_data = SNaQ.readtableCF(cf_path)
    start_tree = readTopology(species_tree_path)
    run_seed = seed + h
    Random.seed!(run_seed)
    prefix = joinpath(output_dir, "snaq_h$(h)")
    network = SNaQ.snaq!(deepcopy(start_tree), cf_data; hmax=h, filename=prefix,
                         runs=n_runs, seed=run_seed)
    score = network_score(network)
    isfinite(score) || error("Non-finite SNaQ score for hmax=$(h)")
    network_path = joinpath(output_dir, "snaq_network_h$(h).newick")
    open(network_path, "w") do io
        println(io, writeTopology(network))
    end
    scores_path = joinpath(output_dir, "snaq_scores_h$(h).tsv")
    open(scores_path, "w") do io
        println(io, "hmax\truns\tseed\tscore")
        println(io, "$(h)\t$(n_runs)\t$(run_seed)\t$(score)")
    end
    require_file(network_path, "Final SNaQ network")
    require_file(scores_path, "SNaQ score table")
    !isempty(added_workers) && rmprocs(added_workers)
end

function main()
    isempty(ARGS) && error("Usage: snaq.jl cf <gene_trees> <cf_output> | run <cf_table> <species_tree> <output_dir> <cpu_processes> <hmax> <runs> <seed>")
    mode = ARGS[1]
    if mode == "cf"
        length(ARGS) in (3, 4) || error("cf mode expects gene trees, output and optional mapping")
        calculate_cf(ARGS[2:end]...)
    elseif mode == "run"
        length(ARGS) == 8 || error("run mode expects exactly 8 arguments")
        run_network(ARGS[2], ARGS[3], ARGS[4], parse(Int, ARGS[5]),
                    parse(Int, ARGS[6]), parse(Int, ARGS[7]), parse(Int, ARGS[8]))
    else
        error("Unknown mode: $(mode)")
    end
end

main()
